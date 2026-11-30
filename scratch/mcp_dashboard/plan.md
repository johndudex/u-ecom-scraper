# MCP dashboard + ping-free audit — build plan REV 2 (W0-ratified 2026-11-30)

Mission (user's three asks, ratified in `scratch/mcp_dashboard/w0_decisions.md`):
1. A dashboard listing all MCP users and tokens.
2. Audit trail hides session-start pings by default everywhere + purges ping rows after 7 days.
3. Usage per user and per token, ping-free.

Ground truth: `scratch/mcp_dashboard/inventory.md` (all citations below are file:line
against the working tree 2026-11-30, branch `wave-42e-antibot-section`). Built
guardian-gated TDD: every wave lands red-first tests then code, gate EXIT=0 before the
next wave.

**REV 2 (2026-11-30)** — folds in BOTH critiques, `critique_security.md`
(0 BLOCKER / 2 MAJOR / 4 MINOR) and `critique_consistency.md` (1 CRITICAL / 2 MEDIUM /
3 LOW / 4 INFO; the CRITICAL was **reproduced live in the django container**, Django
5.2.19). Amendments are tagged `REV 2 (sec-Fn)` / `REV 2 (cons-Fn)` with their finding
ids. Decision log at §9. Both REV 1 open questions are now RESOLVED (§8).

---

## §0 Objectives / non-goals

**Objectives**
- **O1 — Dashboard** (`/mcp/overview/`): one staff-only server-rendered page showing
  (a) every MCP service user, (b) every token, (c) per-token usage drilldown,
  (d) an operator-keys card. W0 decision 2 ("Own page, staff login"; NOT the Django
  admin).
- **O2 — Ping-free by default everywhere + 7-day purge**: the three enumeration
  sentinels stay WRITTEN verbatim (mirror-first contract untouched) but are hidden by
  default on the dashboard, the `McpToolCall` admin changelist, and
  `/api/mcp/admin/usage/`; a new retention fold deletes ping rows older than 7 days.
  W0 decision 1 (user amendment: "record but hide, and clear after 7 days"; real calls
  keep the 90-day window). "Every surface" includes the admin changelist as a
  FIRST-CLASS toggle — visible facet, not a documented-only param (REV 2 cons-F1).
- **O3 — Ping-free usage aggregation**: per user and per token — total real calls,
  30-day calls, ok/error split, per-tool breakdown. W0 decision 3 ("Totals + 30d +
  per-tool").

**Non-goals**
- **No new dependencies** (httpx already present; nothing else needed — inventory F).
- **No real-time streaming / auto-refresh**: server-rendered page, manual reload. The
  health dashboard's 10 s poll (`health.html:137`) is deliberately NOT copied — every
  refresh re-aggregates against Postgres (inventory D flag 5).
- **No client-visible surface change**: staff-only page; the seam write path
  (`/api/mcp/usage/`), the partner API behavior, and the MCP protocol surface are
  untouched. Ping rows still land verbatim (contract §5, `plan_contract.md:132-183`).
  `mcp_service` remains **behaviorally** untouched — the one service-side edit in this
  wave is a cross-reference COMMENT at `middleware.py:72-84` (cons-F7, no behavior
  change; one cheap service gate run proves it in W1). REV 2 (sec-F2): the
  `/docs/sync_api` spec page gains corrected parameter documentation for the
  x-admin-plane usage endpoint — served to logged-in users, catalog-safe, no behavior.
- **No cache layer in v1** (see §3 threshold).
- **No migrations / schema changes**: `McpToolCall`'s field set stays closed-pinned
  (`test_mcp_models_admin.py:139-152`); all queries ride existing indexes
  (inventory A index map). REV 2 (sec-F4): the `McpTool.name` VALIDATOR change
  (§1) is code-only — no migration.

---

## §1 Definitions

**PING_TOOL_NAMES** — exactly three tool-name sentinels, no others:

```python
PING_TOOL_NAMES = ("__list__", "__skills_list__", "__resources_list__")
```

- `__list__` ← `tools/list` (`mcp_service/middleware.py:72, 174-187`);
  `__skills_list__` ← `skills/list` (`middleware.py:83, 89`); `__resources_list__` ←
  `resources/list` (`middleware.py:84, 252-265`). These three are the complete
  enumeration set — `initialize` and `resources/templates/list` are deliberately never
  rows at all (`plan_contract.md:178-181`), so nothing else exists to classify.
- **`skill:<name>` rows are REAL usage.** A skills-get / skill-URI read
  (`middleware.py:214-218, 230-250`) fetches actual content — it is not a handshake or
  enumeration ping — and is counted in every "real calls" metric. Say this on the page
  footnote too, so nobody "fixes" it later.
- **Ping-ness is by TOOL NAME regardless of `ok`.** A failing ping row (e.g.
  `authz_denied` on `__skills_list__`, `middleware.py:334-355`) is still a ping: hidden
  by default, purged at 7 days. "Real calls" = rows whose `tool` is not in
  PING_TOOL_NAMES, failures included (D4 stands for real rows).
- **REV 2 (sec-F4) — sentinel-name collision class**: a future catalog tool NAMED
  exactly like a sentinel would have its REAL rows hidden by default and purged at
  7 days — silent real-usage loss, exactly the class this wave guards against. The
  `McpTool.name` validator regex `^[a-zA-Z0-9_-]{1,64}$` (`models.py:750-759`) ACCEPTS
  the sentinel names today. W1 closes it: the validator additionally rejects the three
  sentinel names (+ drift test). Current frozen catalog verified clean (24
  operationIds, none sentinel-shaped; `resync_catalog` compares only, creates no names
  — `mcp_admin.py:1104-1113`), so no existing data is affected.
- **Presentation, not data**: the equality contract (`rows_created == calls_made`,
  sentinels first-class) is the WRITE side and does not move. Every surface that
  filters pings must label the metric "real calls (enumeration pings excluded)" so a
  future e2e reconciliation (`scratch/mcp*/e2e/verify_usage.py` counts ALL rows DB-side)
  doesn't file a false drift bug (inventory F "equality contract is load-bearing").

**MCP user (primary plane)** — the service-account user owning ≥1 McpToken via
`token.api_key.user` (inventory E; mint always creates the ApiKey+McpToken pair,
`admin.py:654-681`, `mcp_admin.py:685`). Every tenancy check in the codebase walks this
path (`mcp_seam.py:150`, `mcp_admin.py:1152`).

**Operator-key plane (secondary)** — `OperatorKey.owner` + `McpAdminAudit.actor`
(`models.py:1007-1012, 1086-1092`): the management-plane "who", orthogonal to token
usage. Shown as a separate, clearly labeled card — never merged into the usage tables.

**Scope statement**: the dashboard shows both planes in separate sections; usage
aggregation (§3) covers the token plane only.

---

## §2 Dashboard page

**Route** — app-level, beside the existing MCP docs entry:

```python
path("mcp/overview/", views.mcp_overview, name="mcp_overview"),
```

in `webapp/scraper/urls.py` next to `mcp/docs/` (`urls.py:118`).

**Auth — DECIDED: `@login_required` + `user.is_staff` check, 404 for non-staff.
(§8.1 — RESOLVED, stands.)**

Justification:
- W0 decision 2 ratifies "staff login". The mechanics were open; now closed (§8).
- The house has NO `is_staff` view gate — every dashboard is plain `@login_required`
  (`health_dashboard` views.py:3082, `health_api` :3024, `mcp_docs` :4620) — but every
  existing page is either global-infra (health — no tenant data) or own-data
  (`/intake/tokens/` — own-key-only, `tokens.py:124-140`). This page is the first
  **cross-tenant** one: ALL users' token prefixes, usernames, call volumes, and
  `error_class` values (help_text: "Staff-only, never client-visible",
  `models.py:948-950`). `is_staff` matches the house's own operator concept:
  OperatorKey staff-scope requires `owner.is_staff` (`models.py:1021-1027`), and
  superusers always carry `is_staff=True`. The Django admin — the is_staff audience —
  already shows this exact data class (`McpTokenAdmin`, `McpToolCallAdmin`,
  `admin.py:727-753`), so the exposure class is unchanged (sec verified-clean 1).
- Failure mode is a 404 (no-oracle, `tokens.py` precedent), not a redirect that
  confirms the page exists.

**View shape** — server-rendered, one view, following the `mcp_docs` precedent
(`views.py:4620-4647`) not the health pair: the data is tables, not live probes.

```python
@login_required
def mcp_overview(request):
    if not request.user.is_staff:
        raise Http404()
    include_pings = mcp_usage.wants_pings(request.GET.get("pings"))
    token_id = _parse optional ?token=<id> drilldown selector (invalid → None)
    context = mcp_usage-backed sections (see below)
    return render(request, "scraper/mcp_overview.html", context)
```

New template `webapp/scraper/templates/scraper/mcp_overview.html`: extends
`scraper/base.html`, uses the panel/`panel-header`/table classes of the
health/mcp_docs family (`mcp_docs.html:556-577` table markup as the model). No JS, no
fetch loop.

**Sections**
- **(a) Users table** — one row per service user (from `users_with_tokens()`, §3):
  username, active tokens, revoked tokens, expired tokens, total real calls, 30d real
  calls, last real activity (`Max(created_at)`; "—" when the user has only ever
  pinged). Zero-call users still listed (a minted pair with no traffic is exactly the
  thing an operator wants to see) — and a user whose every token is revoked/expired
  still listed (REV 2 cons-F4: seeded + pinned in W1).
- **(b) Tokens table** — one row per McpToken: prefix (NEVER raw), name, user,
  tools count (`Count("enabled_tools")` annotation, `mcp_admin.py:483-488`
  precedent), status bucket active/expired/revoked, real calls total, real calls 30d,
  `last_used_at` (introspection stamp, throttled 300 s — `mcp_seam.py:44`) AND last
  real call (from aggregation; label both distinctly), last `error_class` (latest
  failing real row, raw value e.g. `tool_error:-32000`).
- **(c) Per-token drilldown** — `?token=<id>` renders under the tokens table: per-tool
  breakdown (`per_token_by_tool`), ok/error split per tool, and the error-family split
  (§3 prefix rule). Token rows link to their drilldown.
- **(d) Operator-keys card** — every OperatorKey: owner username, scope, prefix,
  created / last_used / revoked, plus per-owner "N admin actions, last at <ts>" from
  one grouped McpAdminAudit query. Caption: management plane, distinct from token
  usage (§1). REV 2 (cons-F9) note for the guardian: this card is an addition beyond
  the literal three asks — grounded in inventory flag 8, kept separate and labeled.

**Ping toggle** — every table is ping-free by default; page header renders
`Ping rows: hidden · show` ↔ `?pings=1` / `?pings=` link that PRESERVES the `?token=`
drilldown param. A page footnote states the exclusion set by name and that
`skill:<name>` reads ARE counted (§1).

**Links in**
- Sidebar: new link beside Health (`base.html:468-471`), wrapped in
  `{% if user.is_staff %}` (new conditional block; NOT inside the superuser-only
  block at :476-482 — staff is the audience, and superusers see it too since
  `is_superuser ⇒ is_staff`).
- `/mcp/docs/` §6: one line pointing at the overview page, **template-gated
  `{% if user.is_staff %}`** (REV 2 sec-F5/cons-F6 — mcp_docs renders to every
  logged-in user, `views.py:4620`; an ungated link would advertise a URL that 404s
  for non-staff, a weak route-existence oracle and a contradiction of the no-oracle
  posture above). Pinned in the W2 page test: non-staff render → link absent from
  the docs body.

**Leak discipline** (lighter regime than client pages but invariants bind — inventory
F): prefixes only, never `mcp_`/`pk_`/`opk_` raw shapes, never `key_hash` /
`paired_key_secret`; the new page test re-pins this page-wide (§5).

---

## §3 Aggregation module

**Single module: `webapp/scraper/mcp_usage.py`** (new; imports only
`scraper.models` — no circularity, retention.py may import it). It owns
PING_TOOL_NAMES and all aggregation; the view, admin, retention, and the usage API
consume it. Pure queryset/dict functions, no caching, no models of its own.

**API**
```python
PING_TOOL_NAMES: tuple[str, ...] = ("__list__", "__skills_list__", "__resources_list__")

def is_ping_tool(name: str) -> bool          # name in PING_TOOL_NAMES
def wants_pings(value) -> bool               # "1"/"true"/"yes" (page + admin toggle)
def error_family(error_class: str) -> str    # split on first ":" → "tool_error"

def calls_queryset(include_pings: bool = False)
    # McpToolCall.objects.all() or .exclude(tool__in=PING_TOOL_NAMES)

def users_with_tokens() -> list[dict]
    # McpToken.objects.exclude(api_key__isnull=True)
    #   .values("api_key__user_id", "api_key__user__username").distinct()

def token_counts_per_user(now) -> dict[int, dict]
    # grouped on McpToken: total / active / revoked / expired (see bucket logic)

def per_user_summary(include_pings=False, *, now=None) -> dict[int, dict]
    # user_id -> {username, total, total_30d, errors, errors_30d, last_call_at}

def per_token_summary(include_pings=False, *, now=None) -> dict[int, dict]
    # token_id -> {total, total_30d, errors, last_call_at}
    # REV 2 (cons-F4): a ping-only token yields the key PRESENT with total == 0
    # (0, never null/absent) — pinned at the aggregation layer, not just "—" at
    # page level.

def per_token_by_tool(token_id: int, include_pings=False) -> list[dict]
    # [{tool, calls, errors, error_families: {family: count}}]

def last_error_class_by_token(include_pings=False) -> dict[int, str]
```

**Query shapes and index justification** (index map: inventory A — `tool` db_index +
`("tool","-created_at")` composite, `("token","-created_at")` composite, `created_at`
db_index, implicit token FK index; `ok`/`error_class` NOT indexed):

- **Per-user / per-token summaries: ONE grouped query each** with conditional
  aggregation —
  `calls_queryset(...).values("token__api_key__user_id").annotate(total=Count("id"), total_30d=Count("id", filter=Q(created_at__gte=cutoff30)), errors=Count("id", filter=Q(ok=False)), last_call_at=Max("created_at"))`
  (per-token: `values("token_id")`). This is a single scan/group over a table bounded
  by the 90-day retention window; the 30d split is a conditional `Count`, NOT a second
  query, and NOT a `created_at` WHERE — so the missing `(user, created_at)` index
  never matters. **30d boundary semantics (REV 2 cons-F4): `created_at__gte` — a row
  at exactly `now-30d` is IN; the choice is documented and pinned by an exactly-30d
  seeded row.**
- **`ok` is NEVER a standalone global WHERE.** It appears only inside conditional
  aggregates (after the row set is assembled) or in the `last_error_class` subquery
  AFTER `token=` narrowing (below) — the inventory's "never filter on unindexed `ok`
  alone at scale" rule.
- **Ping exclusion** `exclude(tool__in=PING_TOOL_NAMES)`: an anti-join on the indexed
  `tool` column / `("tool","-created_at")` composite — cheap at any volume this table
  will see inside 90 days.
- **`per_token_by_tool(token_id)`**: `.filter(token_id=…)` first — rides
  `("token","-created_at")` — then group by `tool`; the error-family split is a
  sibling `values("error_class")` group on the same token-filtered queryset (tiny),
  families derived in Python via `error_family` (compound classes like
  `tool_error:-32000`, `middleware.py:70`, must not multiply the group count).
- **`last_error_class_by_token`**: `McpToken` queryset annotated with
  `Subquery(McpToolCall.objects.filter(token=OuterRef("pk"), ok=False).exclude(pings).order_by("-created_at").values("error_class")[:1])`
  — `ok=False` applies only after the token-FK narrowing rides the
  `("token","-created_at")` composite. Token count is small (3 active pairs per
  service user cap), so per-token subqueries are bounded by construction.
- **Users/tokens with zero real calls still appear**: summaries are dict-keyed by
  user_id / token_id; the view LEFT-merges them over `users_with_tokens()` and the
  McpToken list (grouped-annotation joins over the FK would drop zero-call rows —
  INNER-join semantics).
- **Token status buckets** replicate `McpToken.is_active` (`models.py:892-898`) as
  conditional Q annotations: active = `revoked_at is null AND (expires_at is null OR
  expires_at > now)`; revoked = `revoked_at` set (terminal); expired = not revoked,
  `expires_at <= now`. The Python property stays canonical for single rows; a drift
  test pins annotation == property (§5) — REV 2 (cons-F4): the drift pin now has
  seeded revoked AND expired rows to bite on (REV 1 only seeded active ones).
- **Operator card**: OperatorKey plain list + one
  `McpAdminAudit.values("actor_id").annotate(n=Count("id"), last=Max("created_at"))`
  (rides the `(actor, -created_at)` meta index, `models.py:1123-1124`).

**No cache in v1 — threshold where that changes.** Precedent: the health dashboard
polls live with zero server-side caching (`views.py:3024-3057`; no `CACHES` setting
exists, inventory D). Row volume is small (first aggregation consumer, ≤90-day
horizon, small token count) and the page is staff-on-demand, not polled; the nightly
beat runs the purge, not this page, and the first-run purge volume ≈ 0 (table live
since 11-27 — all pings younger than 7d at deploy). **When McpToolCall exceeds ~1M
rows or page render exceeds ~500 ms**, add a 60 s cache or a beat-computed rollup
table — the `mcp.usage` mirror log on the service stays the durable reconcilable
record either way (`middleware.py:91-106`). At that scale also revisit a
`(token, tool)` composite index for `per_token_by_tool` (none exists today;
explicitly out of scope — §0 no-migrations).

---

## §4 Ping hide + purge

### (a) DRY constant + admin changelist default + the ping toggle

- `PING_TOOL_NAMES` lives ONCE in `webapp/scraper/mcp_usage.py`. Consumers:
  `mcp_usage` itself, `retention.py` (purge), `admin.py` (changelist default),
  `api/mcp_admin.py` (usage API default). **Do NOT import from `mcp_service`** — it is
  a separate container/package with its own pytest.ini; its write-side sentinels
  (`middleware.py:72-84`) stay where they are. Cross-container agreement is pinned by
  tests on both sides (Django: exact-tuple test §5; service: existing sentinel pins at
  `test_usage_d4.py:90,355,357,401`) — a unilateral rename on either side fails its
  own suite, so the constant cannot drift silently. REV 2 (cons-F7): make the pin
  visibly two-sided with reciprocal cross-reference COMMENTS (no imports, containers
  stay decoupled): the W1 exact-tuple test docstring names
  `mcp_service/tests/test_usage_d4.py` as its counterpart, and a comment at
  `middleware.py:72-84` names `webapp/scraper/mcp_usage.py`.

- **REV 2 (cons-F1 — CRITICAL, reproduced live): the admin ping toggle is a
  no-op `SimpleListFilter`, NOT a bare documented `?pings=1` param.** On Django 5.2,
  `?pings=1` is not a reserved GET param and `lookup_allowed("pings","1")` returns
  True, so it survives to `ChangeList.get_queryset`, where leftover params are
  applied as `qs.filter(pings="1")` → `FieldError` → `IncorrectLookupParameters` →
  `changelist_view` redirects to `?e=1` (error banner, pings still hidden). Reproduced
  live in the django container (Django 5.2.19):
  `rf.get('/x/', {'pings': '1'}); ma.get_changelist_instance(req)` →
  `IncorrectLookupParameters: Cannot resolve keyword 'pings' into field`. The fix
  CONSUMES the param so it never reaches the leftover filter, and renders the visible
  toggle in one move (closing §8.2):

```python
class PingToggleFilter(admin.SimpleListFilter):
    """Consumes the ?pings param so the changelist never applies it as a
    leftover field lookup (Django 5.2 → IncorrectLookupParameters → ?e=1
    bounce — reproduced 2026-11-30) and renders the visible 'show' toggle.
    The exclusion itself lives in McpToolCallAdmin.get_queryset."""
    title = "ping rows"
    parameter_name = "pings"

    def lookups(self, request, model_admin):
        return (("1", "show"),)

    def queryset(self, request, queryset):
        return queryset  # no-op: get_queryset owns the exclusion


@admin.register(McpToolCall)
class McpToolCallAdmin(admin.ModelAdmin):
    list_filter = ("ok", "tool", "error_class", PingToggleFilter)
    ...

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if mcp_usage.wants_pings(request.GET.get("pings")):
            return qs                   # ?pings=1 (the facet toggle's link)
        tool = request.GET.get("tool") or request.GET.get("tool__exact") or ""
        if tool and mcp_usage.is_ping_tool(tool):
            return qs                   # explicit ping-name filter = intent
        return qs.exclude(tool__in=mcp_usage.PING_TOOL_NAMES)
```

  (`expected_parameters()` removes `pings` from `lookup_params` → no FieldError;
  `request.GET` still carries it, so `get_queryset` reads it unchanged.)
  Everything else in `McpToolCallAdmin` (`admin.py:727-753`) is untouched:
  read-only permissions, `search_fields`, `raw_id_fields`, `date_hierarchy`. No
  custom admin template — the filter facet IS the visible affordance.

  Mechanics notes (REV 2 cons-F2/cons-F3 — corrected from REV 1):
  - **The `tool` facet is ping-free BY DEFAULT — a feature, pinned.** On Django 5.2 a
    plain CharField in `list_filter` gets the catch-all `AllValuesFieldListFilter`,
    whose `lookup_choices` are computed from `model_admin.get_queryset(request)` —
    i.e. from our override. So by default the facet lists only non-ping tool names
    (consistent with the ping-free count); sentinel names appear in the facet only
    once the queryset is already ping-visible (`?pings=1` set, or an explicit
    `?tool=<sentinel>` URL). Discoverability of ping rows is carried by the
    PingToggleFilter facet instead. W3 pins: default changelist body contains no
    sentinel facet link; `?pings=1` body does.
  - **Facet param provenance**: `AllValuesFieldListFilter` emits `?tool=<value>`
    (`lookup_kwarg = field_path`); `tool__exact` is `BooleanFieldListFilter`'s shape
    (e.g. `ok__exact`). The intent check keeps reading both keys for robustness —
    but attribute it correctly: the `tool` key is the one the facet actually emits.
  - **Bookmark/URL replay, not "saved filters"**: Django admin has no user-saved-filter
    views, and this admin is fully read-only so `_changelist_filters` replay never
    fires. What actually replays is operator bookmarks and typed URLs — and a
    bookmarked `?pings=1` was exactly the cons-F1 breakage (now works: the filter
    consumes the param and `get_queryset` honors it). The intent-rule conclusions
    stand: a bookmarked `?tool=__list__` keeps showing ping rows.

### (b) Usage API `include_pings` default

`usage_list` (`mcp_admin.py:1142-1173`) gains the param, applied AFTER the scope
filter. REV 2 (cons-F5): `tool` is parsed at `mcp_admin.py:1157` inside the
row-filter block — the implementation must hoist that parse above the exclusion (or
insert the exclusion after it); parse `tool` once at the top, let the exclusion and
the existing row-filter block share it (no behavior change to existing filters):

```python
tool = (request.GET.get("tool") or "").strip()     # HOISTED (REV 2 cons-F5)
...
if not _parse_bool(request.GET.get("include_pings"), default=False):
    if not (tool and mcp_usage.is_ping_tool(tool)):   # explicit ping-name = intent
        qs = qs.exclude(tool__in=mcp_usage.PING_TOOL_NAMES)
```

- `_parse_bool` is the house lenient parser (`mcp_admin.py:412`, same pattern as
  `include_revoked` at :806). Default **false** per W0 decision 1.
- The **explicit-tool intent rule** keeps `?tool=__list__` returning ping rows
  first-class — that exact assertion (`test_mcp_admin_api_usage_audit.py:135`) stays
  green untouched, preserving the contract's "'__list__' is first-class" semantics:
  filtering BY a ping name is asking for pings.
- **REV 2 (sec-F1) — the authorized existing-test edit set is FOUR edits / SIX
  request lines, all in `test_mcp_admin_api_usage_audit.py`, all shaped as "append
  `include_pings=true` to the request; assertions unchanged":**
  1. `test_self_sees_own_tokens_only_staff_sees_all` (:90) — the self request (:91,
     no-params; asserts `total_items == 3` at :97) and the staff request (:101,
     no-params; asserts `total_items == 4` at :102);
  2. `test_filters_ok_tool_error_class_token_call_id_exact` (:123) — `?ok=true`
     (:130, asserts 2 — the ok ping counts) and `?token_id=own` (:138, asserts 3);
  3. `test_pagination_bounds` — `?page_size=2` (:156, un-filtered — asserts
     `total_items == 3` :157, `total_pages == 2` :158);
  4. **NEW (sec-F1): `?page_size=2&page=2` (:160)** — under default exclusion the
     self scope has 2 real rows / 1 page, so `_paginate` raises `invalid_page` → 422
     (`mcp_admin.py:456-459`), failing `:161` (asserts 200) and KeyErroring `:162`.
     Appending `&include_pings=true` restores the 3-row/2-page geometry the
     assertions describe.
  Verified safe WITHOUT edits: `:129 ?ok=false` (the ping is ok=True), `:134
  ?tool=ci_tool_a`, `:135 ?tool=__list__` (intent rule), `:136 ?error_class`,
  `:141-143 ?call_id` exact, `:164 ?page=99` (asserts the 422), `:108-121` foreign
  token (ci_tool_b, real), `:145-153 test_row_field_set_closed` (finds `call-1`, a
  real row), the authz matrix. Every equality/write-path pin
  (`test_usage_d4.py`, `test_mcp_seam.py` — its USAGE_URL is the seam WRITE path
  at :55 — e2e scripts) stays green untouched: the write side does not change.
  Collision sweep (both critiques, verified): no other consumer of the usage LIST
  endpoint anywhere in webapp/src/scratch.
- **Documentation (REV 2 sec-F2 adds the spec ripple)**:
  - `scratch/mcp_admin_api/plan.md` §3 row 12 params cell (:233) += `include_pings
    (default false; explicit ping-name tool filter implies pings)` + a one-line note
    in §5.2.
  - **`docs/specs/sync_api.yaml:2507-2537`** carries the full param list for
    `GET /api/mcp/admin/usage/` (`page`, `pageSize`, `ok`, `tool`, `error_class`,
    `token_id`, `call_id`) and the sentence "The internal `__list__` pseudo-call rows
    are first-class here" (:2515-2516) — both go stale after this change. W3 amends:
    add the `include_pings` boolean param (default false; explicit ping-name `tool`
    filter implies pings) and a one-clause fix to the first-class sentence ("…under
    an explicit `__list__`-style `tool` filter or `include_pings=true`). Safe: the
    path is `x-admin-plane: true`, which `mcp_catalog.py` skips before tool
    derivation — a params/description edit cannot ripple into the MCP tool catalog or
    the seed drift tests. The spec is served to logged-in users (`/docs/sync_api`,
    `views.py:4607-4610`).
  - `mcp_docs.html` §6: the urlconf-derived endpoint table lists NO params
    (methods/path/scope/description, `mcp_admin.py:1346+`) — per the mission's
    conditional no params column is added; ONE prose sentence near the "read your own
    usage rows" scope summary (mcp_docs.html:526-531) notes usage reads omit
    enumeration pings by default with the `?include_pings=true` escape, plus the
    staff-gated link to `/mcp/overview/` (§2).
  - Do NOT touch `scratch/mcp/plan_contract.md` — it is the normative WRITE contract
    and the write side does not change.

### (c) Retention: 7-day ping purge

- New setting in `webapp/config/settings.py` right after
  `RETENTION_DAYS_MCP_TOOL_CALLS` (:558-560):

```python
RETENTION_DAYS_MCP_PING_ROWS = config("RETENTION_DAYS_MCP_PING_ROWS", default=7, cast=int)
```

  (env-overridable like its siblings; `days <= 0` disables — the kill switch. Naming
  note REV 2 cons-F8: subset-named where siblings are model-named
  (`..._MCP_TOOL_CALLS`/`..._MCP_ADMIN_AUDIT`) — self-descriptive, accepted.)
- New fold in `webapp/scraper/retention.py`, same job-independent shape as
  `_purge_mcp_tool_calls` (:735-755):

```python
def _purge_mcp_ping_rows(now) -> int:
    days = int(getattr(settings, "RETENTION_DAYS_MCP_PING_ROWS", 7) or 0)
    if days <= 0:
        return 0
    cutoff = now - timezone.timedelta(days=days)
    total, _ = McpToolCall.objects.filter(
        tool__in=PING_TOOL_NAMES, created_at__lt=cutoff
    ).delete()
    if total:
        logger.info("retention: purged %d MCP ping row(s) older than %dd", total, days)
    return total
```

- **Placement: called in `purge_retention` BEFORE the 90-day sweep** —
  `retention.py:703-707` becomes sessions fold → `mcp_ping_rows_purged` →
  `mcp_tool_calls_purged` → `mcp_admin_audit_purged`. REV 2 (sec-F3): the selectors
  OVERLAP, not disjoint — a ping row older than 90d matches both the 7d ping selector
  and the 90d sweep's plain age selector. Data-safe either order (both folds are
  plain windowed `.delete()`s: Django fast-path single DELETE, no receivers, no
  children; PROTECT guards token deletion, not call deletion), but **the order is
  load-bearing for REPORT ATTRIBUTION**: ping-first attributes >90d-old ping rows to
  `mcp_ping_rows_purged` (chosen — the ping-noise number should read on the ping
  key); reversed, they would silently count under `mcp_tool_calls_purged`. Do not
  reorder without noting the attribution shift. "Batched like existing sweeps" = the
  house's job-independent fold shape IS the plain windowed delete (the id-cursor
  batching at :657-701 is only for job children); matching the sibling keeps the file
  consistent. Query rides the `("tool","-created_at")` composite per sentinel value.
- Report key `mcp_ping_rows_purged`; dry-run preview key `mcp_ping_rows_expired`
  beside the existing MCP previews (`retention.py:598-604`). REV 2 (sec-F6): the
  preview mirrors the sibling guard shape — `days <= 0 → report 0` (`if ping_days > 0
  … else 0`, exactly the `mcp_days` pattern at :598-604) so a disabled knob never
  previews a count; the W1 kill-switch test asserts BOTH legs (purge returns 0 AND
  preview reports 0).
- **No new beat entry** — rides the existing daily `purge-retention` crontab
  (`settings.py:242-245`, 03:17), exactly as `RETENTION_DAYS_MCP_TOOL_CALLS` did
  (`settings.py:554-557` comment).
- **Contract note**: mcp_service equality tests are unaffected — flush is
  immediate/eager at write time (`MCP_USAGE_FLUSH=eager`, D4/W4) and the nightly
  purge only deletes rows ≥7 days old, which no equality assertion can observe; the
  e2e verify scripts count DB rows written during the run itself. Pinned by the §5
  purge test (old ping rows vanish, real rows of every age inside 90d survive).

---

## §5 Tests (all NEW files; the only existing-file edits are the four §4b-flagged edits in `test_mcp_admin_api_usage_audit.py`)

**`webapp/tests/test_mcp_usage_aggregation.py`** (red-first, W1) — fixture: one
service user with 2 tokens, another with 1, a third user with a minted pair and ZERO
calls; rows seeded: real ok `check_site`, real fail `tool_error`, real fail
`tool_error:-32000`, ping `__list__` ok, ping `__skills_list__` fail (still a ping),
ping `__resources_list__` ok, REAL `skill:playbook` read, one real row aged 31d
(outside 30d), one aged 29d (inside), **one aged EXACTLY 30d (IN — pins the
`created_at__gte` boundary choice; REV 2 cons-F4)**; **token lifecycle seeds: one
revoked token and one expired token (REV 2 cons-F4) + a user whose every token is
revoked (must still appear in users_with_tokens/merge) + one ping-only token**:
- `per_user_summary` default excludes exactly the 3 pings, counts the `skill:` read
  and both real failures; `include_pings=True` adds the 3; 30d window: 29d in, 31d
  out, exactly-30d IN; errors counts real failures; `last_call_at` correct.
- `per_token_summary` same math at token grain; **the ping-only token yields its key
  with `total == 0` (never null/absent) under the default (REV 2 cons-F4)**.
- `per_token_by_tool`: per-tool rows, ok/error split, error families collapse
  `tool_error:-32000` + `tool_error` → family `tool_error` (counts distinct), and the
  raw class is preserved inside the family bucket list.
- Zero-call user and zero-call token appear in the merged view shapes (dict
  completeness, not queryset emptiness).
- Token-bucket annotation == `is_active` property per seeded token (incl. revoked,
  expired, and expired-then-extended reactivation, `models.py:863-870` posture) —
  drift pin with real revoked/expired rows to bite on (REV 2 cons-F4).
- `PING_TOOL_NAMES` exact-tuple pin (three names, no `skill:`) — docstring
  cross-references `mcp_service/tests/test_usage_d4.py` as the service-side
  counterpart pin (REV 2 cons-F7).
- **REV 2 (sec-F4) sentinel-name guard**: `McpTool.name` validator REJECTS each of
  the three sentinel names (and `full_clean()` raises on a sentinel-named tool) —
  pins the §1 collision-class guard; current catalog stays clean by construction.

**`webapp/tests/test_mcp_ping_purge.py`** (red-first, W1) —
`@override_settings(RETENTION_DAYS_MCP_PING_ROWS=7, RETENTION_DAYS_MCP_TOOL_CALLS=90)`
seeded via the `_aged_call` backdated-`created_at` pattern
(`test_mcp_seam.py:630-638` — pattern reused, file untouched):
- 8d-old `__list__` row → purged; 6d-old `__list__` row → kept;
- 8d-old real `check_site` row → kept (no over-purge into the 90d window);
- 89d-old real row → kept (still the 90d sweep's business, not this fold's);
- **91d-old `__list__` row → purged and counted under `mcp_ping_rows_purged` even
  though it also matches the 90d selector — the ordering/attribution pin (REV 2
  sec-F3; with the fold running first, `mcp_tool_calls_purged` then reports 0)**;
- report key `mcp_ping_rows_purged` correct; dry-run preview key
  `mcp_ping_rows_expired` correct and deletes nothing;
- `RETENTION_DAYS_MCP_PING_ROWS=0` disables — **BOTH legs asserted: purge returns 0
  AND the preview reports 0 (REV 2 sec-F6)**;
- write-path unaffected: POST a ping row through the real seam view
  (`/api/mcp/usage/`) → still stored (hide happens at read, purge at age — "record
  but hide" both legs pinned).

**`webapp/tests/test_mcp_overview_page.py`** (red-first, W2):
- anonymous (`self.client.logout()`) → redirect to login;
- non-staff user (`create_user(is_staff=False)` + `force_login`) → 404;
- staff (default test superuser — `webapp/conftest.py` autouse fixture +
  DebugAutoLoginMiddleware; `create_superuser` sets `is_staff=True`) → 200; body
  contains prefix, name, usernames; a ping-only token's ping rows absent by default;
  `?pings=1` shows them;
- `?token=<id>` drilldown renders the per-tool breakdown for that token only;
- leak pin: no `mcp_`/`pk_`/`opk_` raw-shape strings, no `key_hash` /
  `paired_key_secret` values anywhere in the body;
- **REV 2 (sec-F5/cons-F6): the `/mcp/docs/` staff link is template-gated — a
  non-staff render of the docs page does NOT contain the overview link (and a staff
  render does).**

**`webapp/tests/test_mcp_ping_visibility_defaults.py`** (red-first, W3):
- Admin — unit level: default `get_queryset` excludes pings (RequestFactory request,
  `test_mcp_models_admin.py:376-384` construction pattern); `?pings=1` escape;
  `?tool=__list__` and `?tool__exact=__list__` intent rule returns ping rows.
- Admin — **REAL changelist level (REV 2 cons-F1, the false-green fix): Django test
  client `GET reverse("admin:scraper_mcptoolcall_changelist") + "?pings=1"` →
  status 200 (NOT the `?e=1` IncorrectLookupParameters bounce this exact URL shape
  produces today on Django 5.2), ping rows present in the changelist queryset; the
  default GET → 200 with ping rows absent; the default body contains no sentinel
  `tool` facet link while the `?pings=1` body does (the cons-F2 facet pin).**
- Usage API: default omits pings (self + staff scopes); `?include_pings=true`
  includes; `?tool=__list__` still returns the row (the untouched-pin guard for
  `test_filters_ok_tool_error_class_token_call_id_exact:135`).

**Untouched and must stay green**: `mcp_service/tests/test_usage_d4.py` (all),
`test_mcp_seam.py` (all — its USAGE_URL is the seam WRITE path, :55),
`test_mcp_models_admin.py` (all — the admin construction test is permission-only; no
`list_filter` pin exists for McpToolCallAdmin), the §4b four edits except their
flagged request lines, e2e scripts, and the docs leak scans
(`test_mcp_docs_page.py:63-83` — nothing in the new prose/link collides with
FORBIDDEN_MARKERS). The full webapp gate is the enforcement.

---

## §6 Waves

**W1 — aggregation + retention + guards (no UI).** `mcp_usage.py` (constant +
helpers + aggregation functions), `RETENTION_DAYS_MCP_PING_ROWS`,
`_purge_mcp_ping_rows` + guarded preview key + placement, the `McpTool.name`
sentinel validator rejection (sec-F4), and the cons-F7 cross-reference comments
(Django test docstring + `middleware.py:72-84` comment — comment-only, no behavior).
Red-first: both W1 test files written and failing before the module/functions exist.
Gate:
```
docker compose exec django pytest webapp/tests/test_mcp_usage_aggregation.py webapp/tests/test_mcp_ping_purge.py -q
docker compose exec django ruff check webapp/ src/
docker compose exec mcp_service pytest -q   # one-off: prove the comment edit is behavior-free
```

**W2 — page + views + links.** `urls.py` entry, `views.mcp_overview`,
`mcp_overview.html`, sidebar link (`base.html` near :468, `{% if user.is_staff %}`),
docs-page staff link (template-gated). Page tests red-first.
Gate:
```
docker compose exec django pytest webapp/tests/test_mcp_overview_page.py -q
docker compose exec django ruff check webapp/ src/
```

**W3 — API param + admin default + docs/spec + flagged edits.** `usage_list`
`include_pings` (with the hoisted `tool` parse, cons-F5), `PingToggleFilter` +
`McpToolCallAdmin.get_queryset`, spec amendments: `scratch/mcp_admin_api/plan.md`
§3 row 12 + §5.2, **`docs/specs/sync_api.yaml:2507-2537` (sec-F2)**, `mcp_docs.html`
§6 sentence + gated staff link, the four flagged edits in
`test_mcp_admin_api_usage_audit.py` (:91, :101, :130, :138, :156, :160), visibility
-defaults tests incl. the real-changelist assertions.
**Full gate** (mind the standing quoting gotcha — single-quote the `bash -c` or
`${PIPESTATUS[0]}` expands stale in the outer shell; judge by the summary line,
`tail -45` for triage):
```
bash -c 'docker compose exec -T django pytest webapp/ -q 2>&1 | tail -45; exit ${PIPESTATUS[0]}'
docker compose exec django ruff check webapp/ src/
```
`mcp_service` is behaviorally untouched (comment-only, proven in W1) — no further
service gate required.

---

## §7 Risks (≤4)

1. **Query cost at scale.** This is the FIRST aggregation consumer of McpToolCall
   (inventory D). All shapes are one-pass conditional-aggregation group-bys bounded
   by the 90-day retention window; `ok` never appears as a standalone global WHERE;
   no user-controlled expensive shape (params are a bool and a token id; no
   auto-refresh). Threshold for revisiting: ~1M rows or >500 ms render → 60 s cache
   or beat rollup (§3); `(token, tool)` composite index only if `per_token_by_tool`
   goes hot.
2. **Default-exclusion mechanics across surfaces.** The admin changelist and the
   usage API change what unfiltered listings return. The admin param mechanics are
   the reproduced-live cons-F1 trap — closed by the param-CONSUMING
   `PingToggleFilter` + a real-changelist test (not just `get_queryset` unit tests,
   which stay green while the changelist errors). The API collision set is complete
   and line-precise: four edits / six request lines (:91, :101, :130, :138, :156,
   :160) in one file (sec-F1; both critiques swept every consumer). Residual: an
   operator surprised by a "missing" row — discoverability carried by the visible
   "ping rows: show" facet toggle, the page footnote, and the spec/docs text.
3. **Purge batch size / first run.** Ping rows are the highest-frequency shape (every
   `tools/list`); the first sweep after deploy clears up to 7 days of them in one
   plain `.delete()` (the sibling fold's shape — `retention.py:750`). Volume is
   bounded (table live since 11-27 → first-run ≈ 0; nightly thereafter bounded by the
   7-day window); if the preview ever reports >~100k ping rows in one sweep, switch
   to pk-batched deletes before arming. `RETENTION_DAYS_MCP_PING_ROWS=0` is the kill
   switch (both legs — purge and preview — tested).
4. **Two user-planes confusion.** Service users (`token.api_key.user`) vs operator-key
   owners (`OperatorKey.owner` / `McpAdminAudit.actor`) — inventory E flag 8. The
   dashboard never merges them: separate sections with explicit captions (§1 scope
   statement, §2d), and usage aggregation covers the token plane only.

---

## §8 Open questions — both RESOLVED (REV 2)

1. **Staff definition for the page gate — RESOLVED: `user.is_staff` stands.**
   Matches OperatorKey staff-scope semantics (`models.py:1021-1027`); superusers
   included (`is_superuser ⇒ is_staff`); the Django admin already shows this data
   class to the same audience (`admin.py:727-753`); no house precedent argues a
   broader audience (every existing gate precedent is equal-or-narrower — sec
   verified-clean 1). No user veto received in the critique round.
2. **Admin "show pings" affordance — RESOLVED: the `PingToggleFilter` visible
   facet toggle.** REV 1 proposed docstring-only `?pings=1`; cons-F1 showed that
   mechanism is broken on Django 5.2 AND that the fix (a SimpleListFilter) renders
   the visible toggle for free — strictly better, no custom template needed.

---

## §9 Decision log

**REV 1 (2026-11-30, planner pass — from inventory + W0 decisions)**
- Route `/mcp/overview/` app-level beside `mcp/docs/`; server-rendered mcp_docs-style
  (not the health poll pair); `@login_required` + `is_staff` + 404 no-oracle.
- `PING_TOOL_NAMES` exactly three sentinels Django-side (`webapp/scraper/mcp_usage.py`);
  `skill:<name>` = real usage; ping-ness by tool name regardless of `ok`.
- Single aggregation module, one-pass conditional aggregation, `ok` never a
  standalone WHERE, no cache v1 (1M-row/500 ms threshold), no migrations.
- Ping purge: `_purge_mcp_ping_rows` in the nightly `purge-retention` fold, 7d
  window, plain sibling-shaped delete, before the 90d sweep.
- Intent rule (explicit ping-name `tool` filter implies pings) to keep the
  `?tool=__list__` first-class pin green untouched; flagged the then-known existing
  -test edits.
- Open questions: staff definition; admin toggle affordance.

**REV 2 (2026-11-30, dual-critique round — both APPROVE-WITH-AMENDMENTS;
security 0 BLOCKER/2 MAJOR/4 MINOR; consistency 1 CRITICAL/2 MEDIUM/3 LOW/4 INFO;
CRITICAL reproduced live in the django container, Django 5.2.19)**
- cons-F1 (CRITICAL): admin `?pings=1` → `IncorrectLookupParameters` → `?e=1` bounce
  on Django 5.2; replaced with the param-consuming no-op `PingToggleFilter` (also the
  visible toggle) + REAL changelist-level tests added (the RequestFactory-only test
  design was false-green). Closes §8.2.
- sec-F1 (MAJOR): authorized existing-test edit set completed to FOUR edits / six
  request lines (:91, :101, :130, :138, :156, :160) — `:160 ?page_size=2&page=2`
  was missing (page-2 empties → 422).
- sec-F2 (MAJOR): spec ripple added — `docs/specs/sync_api.yaml:2507-2537` usage
  params + "first-class" sentence amended (x-admin-plane → catalog-safe).
- sec-F3: purge selectors OVERLAP (>90d pings match both); order retained ping-first
  and now documented as load-bearing for REPORT ATTRIBUTION + pinned by a 91d-ping
  test; "disjoint/not load-bearing" wording dropped.
- sec-F4: sentinel-name collision class (a catalog tool named `__list__` would be
  silently hidden+purged) — validator now rejects the three sentinel names in W1 +
  §1 note + test; current frozen catalog verified clean.
- sec-F5 / cons-F6: docs §6 overview link template-gated `{% if user.is_staff %}` +
  W2 test (absent for non-staff).
- sec-F6: dry-run preview key mirrors the sibling `days > 0` guard; kill-switch test
  asserts both legs.
- cons-F2 (MEDIUM): tool-facet claim corrected — AllValuesFieldListFilter computes
  facets from the overridden `get_queryset`, so the facet IS ping-free by default;
  restated as a feature + pinned (sentinel absent from default facet, present under
  `?pings=1`).
- cons-F3 (LOW): facet emits `?tool=<value>` (not `tool__exact` — that's the boolean
  filter's shape); "saved filters" wording corrected to bookmark/typed-URL replay
  (no user-saved-filter views exist; read-only admin never replays
  `_changelist_filters`).
- cons-F4 (MEDIUM): W1 fixture extended — exactly-30d boundary row (IN, pin the
  `gte` choice), revoked + expired tokens (buckets + drift pin now bite), all-revoked
  user still listed, ping-only token with `total == 0` (key present, never null).
- cons-F5 (LOW): `usage_list` `tool` parse hoisted above the exclusion (sketch
  ordered it before the parse existed).
- cons-F7 (INFO): reciprocal cross-reference comments make the two-sided sentinel
  pin explicit (no imports; one comment-only service touch + one-off service gate).
- cons-F8 (INFO): `RETENTION_DAYS_MCP_PING_ROWS` subset-naming accepted
  (self-descriptive); report keys mirror the sibling family exactly.
- cons-F9 (INFO): operator-keys card recorded as a labeled addition beyond the
  literal three asks (grounded in inventory flag 8) — noted for the guardian.
- cons-F10 (INFO): `:156` re-worded as `?page_size=2` (un-filtered, same effect).
- §8.1 and §8.2 recorded as RESOLVED (see §8).
