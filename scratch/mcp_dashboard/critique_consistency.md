# Consistency critique — MCP dashboard + ping-free audit plan (2026-11-30)

Critic: CONSISTENCY (conventions/parity vs code). Every claim below was checked against
the working tree and, for the Django-admin mechanics, executed live in the django
container (Django 5.2.19).

**Verdict: APPROVE-WITH-AMENDMENTS.** 10 findings: 1 Critical, 2 Medium, 3 Low, 4 Info.
The architecture, W0 fidelity, house-convention fit, and test-collision enumeration all
verify — but the admin `?pings=1` escape hatch is mechanically broken on Django 5.2
(reproduced), and the plan's own W3 test design cannot catch it.

---

## Findings

### 1. CRITICAL — Admin `?pings=1` escape hatch errors the changelist on Django 5.2

**Evidence (reproduced live, django container, Django 5.2.19):**
```
req = rf.get('/x/', {'pings': '1'}); ma.get_changelist_instance(req)
→ IncorrectLookupParameters: Cannot resolve keyword 'pings' into field.
  Choices are: call_id, created_at, error_class, id, latency_ms, ok, token, token_id, tool
```
Mechanics: `?pings=1` is not a reserved GET param (`IGNORED_PARAMS` = page/q/o/ot/op/e/…
only) and `lookup_allowed("pings","1")` returns True (the `FieldDoesNotExist → break`
path, `len(relation_parts)==0 <= 1`). So it survives to `ChangeList.get_queryset`, where
leftover params are applied via `qs.filter(pings="1")` → `FieldError` → wrapped as
`IncorrectLookupParameters` → `changelist_view` catches it and redirects to
`request.path + "?e=1"`. Net behavior: the operator types/bookmarks `?pings=1`, gets
bounced to the error-flag changelist, pings stay hidden. The W0 decision-1 "show pings
toggle in every surface" is not delivered on the admin surface.

**Worse — the plan's test can't catch it:** §5 W3 uses "RequestFactory request,
`test_mcp_models_admin.py:376-384` construction pattern" (verified: that pattern calls
`has_*_permission`/`get_queryset` directly, never `get_changelist_instance`). Green
tests, broken feature.

**Minimal amendment:** consume the param so it never reaches the leftover filter. The
Django-blessed way is a no-op `SimpleListFilter` appended to `list_filter`:
```python
class PingToggleFilter(admin.SimpleListFilter):
    title = "ping rows"
    parameter_name = "pings"
    def lookups(self, request, model_admin): return (("1", "show"),)
    def queryset(self, request, queryset): return queryset  # exclusion stays in get_queryset
```
`expected_parameters()` removes `pings` from `lookup_params` → no FieldError; the facet
renders a visible "show" toggle (which also resolves open question §8.2 for free —
its default can stay docstring-only if the filter's lookups render unobtrusively).
`get_queryset` keeps reading `request.GET.get("pings")` unchanged. Alternative (if
list_filter must stay untouched): strip the key in a `changelist_view` override —
 uglier. And amend the W3 test to add at least one real-changelist assertion:
Django test client `GET /admin/scraper/mcpToolCall/?pings=1` → 200 (this exact URL
shape currently redirects to `?e=1`).

### 2. MEDIUM — "The `tool` facet still lists ping names" is false on Django 5.2

**Evidence:** `list_filter = ("ok","tool","error_class")` (`admin.py:741`); for a plain
CharField, `FieldListFilter.create` falls through to the catch-all registered
`lambda f: True` → `AllValuesFieldListFilter` (verified in the container: registered
tests are Related/Boolean/Choices/Date/AllValues, last-resort). Its `__init__` computes
`lookup_choices` from `model_admin.get_queryset(request)` — i.e. the plan's override —
so the facet lists only non-ping tool names by default. Ping names appear only once the
qs is already ping-visible (`?tool=__list__` set, or `?pings=1`). The "self-documenting;
picking one flips to ping-visible" rationale in §4a mechanics notes is wrong as stated.

**Minimal amendment:** correct the note (facet is ping-free by default — arguably
desirable, consistent with the changelist count) and let finding 1's SimpleListFilter
carry the discoverability. No §5 test change strictly required; optionally pin facet
choices exclude sentinels by default.

### 3. LOW — §4a mechanics-note attributions are wrong (code unaffected)

Django 5.2 `AllValuesFieldListFilter` emits `?tool=<value>` (`lookup_kwarg =
field_path`), NOT `tool__exact` (that's `BooleanFieldListFilter`'s `ok__exact`). The
snippet checks both keys, so behavior is robust — only the note's provenance is wrong.
Also "Saved-filter safety" overstates: Django admin has no user-saved-filter views, and
this admin is fully read-only (`admin.py:746-753`) so `_changelist_filters` replay never
fires; what actually replays is operator bookmarks/typed URLs — and per finding 1 a
bookmarked `?pings=1` breaks. Fix the wording; the intent-rule conclusions stand.

### 4. MEDIUM — W1 fixture misses three aggregation edge cases the mission names

Verified the fixture list in §5 covers: prefix-split error families (`tool_error:-32000`
+ `tool_error` → `tool_error` — inventory flag 4 satisfied), 29d/31d window sides,
zero-call user/token, skill: read counted, ping-fail counted as ping. Missing:
- **Exactly-30d boundary**: implementation is `Q(created_at__gte=cutoff30)` → a row at
  exactly `now-30d` is IN. Not seeded, not pinned. Add one exactly-30d row and pin in.
- **Revoked/expired tokens**: `token_counts_per_user`'s revoked and expired buckets and
  the annotation-vs-`is_active` drift pin (which cites "expired-then-extended
  reactivation, `models.py:863-870`" — comment verified) have no seeded rows. Add one
  revoked and one expired token; the user with every token revoked must still appear.
- **Ping-only token at the aggregation layer**: only the W2 page test exercises a
  ping-only token; `per_token_summary` default must yield `{total: 0, …}` with the key
  PRESENT (0, never null/absent) — pin that in W1, not just "—" at page level.

**Minimal amendment:** extend the §5 W1 fixture sentence with these four seeds.

### 5. LOW — §4b sketch references `tool` before it exists

`usage_list` parses `tool` at `mcp_admin.py:1157` inside the row-filter block; the
sketch places the exclusion "AFTER the scope filter and BEFORE the row filters" yet
conditions on `tool`. Implementation must hoist the `tool` parse (or insert after it).
One-line plan note. Everything else in §4b verifies: `_parse_bool` (`mcp_admin.py:412`),
`include_revoked` precedent (`:806`), `snake_case` param fits, `?tool=__list__` intent
rule keeps `test_..._exact:135` green untouched.

### 6. LOW — Docs-page staff link must be template-gated

§2 "Links in" says "one staff-only line" on `/mcp/docs/` but doesn't specify
`{% if user.is_staff %}`. mcp_docs is visible to every login; an ungated link advertises
the overview URL to non-staff users who then get the 404 — weakening the no-oracle
posture §2 argues for. Specify the conditional (context: `user` is available in
templates; sidebar precedent `base.html:476`).

### 7. INFO — Cross-container drift pin: exists in substance; make it explicit

§4a's claim verified: service side pins all three sentinels as literals
(`mcp_service/tests/test_usage_d4.py:90,355,357,401`), W1 pins the Django exact tuple —
a unilateral rename on either side fails its own suite, so the constant cannot drift
silently. Proposed strengthening (one line each): reciprocal cross-reference comments —
the W1 exact-tuple test names `test_usage_d4.py` as its counterpart, and a comment at
`middleware.py:72-84` names `webapp/scraper/mcp_usage.py` — so a future editor knows the
pin is two-sided (no imports, containers stay decoupled).

### 8. INFO — Env-knob/report-key naming: fits, one cosmetic deviation

`RETENTION_DAYS_MCP_PING_ROWS` matches the family shape (`RETENTION_DAYS_*`,
`config(..., cast=int)`, `days<=0` kill switch, comment block, placement in the MCP
retention block right after `RETENTION_DAYS_MCP_TOOL_CALLS` at `settings.py:558-560`,
no new beat entry — rides `purge-retention` 03:17, `settings.py:242-245`, all verified).
Siblings are model-named (`..._MCP_TOOL_CALLS`, `..._MCP_ADMIN_AUDIT`); this one is
subset-named. Self-descriptive; accept. Report keys `mcp_ping_rows_purged` /
`mcp_ping_rows_expired` mirror `mcp_tool_calls_purged` (`retention.py:707`) /
`mcp_tool_calls_expired` (`:600`) exactly; the fold's shape (job-independent, plain
windowed delete, log line, placement sessions→pings→tool_calls→audit at `:703-710`)
matches `_purge_mcp_tool_calls` (`:735-755`) verbatim. New report keys break nothing:
every existing retention test asserts per-key (`test_mcp_seam.py:652-665`,
`test_mcp_operator_auth.py:967-984`, `test_wave55_retention_anchor_and_trash.py` — no
key-set pins found).

### 9. INFO — W0 fidelity: exact; one labeled addition

Decision 1 (record-but-hide everywhere + 7d purge, real calls 90d): O2/§4 ✓ — modulo
finding 1 the admin toggle is specified but not deliverable as written. Decision 2
(own staff page, not Django admin): O1/§2 ✓ — staff gate + 404 no-oracle reasoned,
sidebar placement beside Health (`base.html:468-471`, NOT the superuser block
`:476-482`) verified against code. Decision 3 (totals + 30d + per-tool): O3/§3 ✓.
The operator-keys card (§2d) is an addition beyond the literal three asks, grounded in
inventory flag 8 and clearly labeled as a separate plane — acceptable, note for the
guardian. `pings` (page/admin) vs `include_pings` (API) split follows each plane's
house style (`?pings=` bare admin param; `include_revoked` API param).

### 10. INFO — Test-edit authorization: verified complete and line-precise

The three flagged edits match the code exactly: seed `__list__` row at
`test_mcp_admin_api_usage_audit.py:63-66`; `:90/:97/:102` (self 3 / staff 4, no-params);
`:130` (`?ok=true` → 2 counts the ok ping) and `:138` (`?token_id=own` → 3);
`:156-157` (`total_items == 3`). Un-flagged rows verify safe under default exclusion:
`:129` `?ok=false` → 1 (ping is ok=True), `:134` `?tool=ci_tool_a` → 2 (real),
`:135` `?tool=__list__` → 1 (intent rule), `:136`, `:141-143`, `:108-121` foreign
token (ci_tool_b real), `:145-153` field-set, authz matrix. Collision sweep: no other
consumer of the usage LIST endpoint anywhere (webapp/src/scrit — only the urlconf-
derived docs table, which lists methods/path/scope/description, NO params:
`mcp_admin.py:1346+`, template `mcp_docs.html:556-577` — verified). Grep for sentinels
across both trees: webapp `__list__` occurrences are the seam WRITE path
(`test_mcp_seam.py:492,511`) and this file; `mcp_service/tests/` pins run in their own
harness, never round-trip Django retention — purge cannot affect them. No old-dated
ping rows seeded anywhere in webapp/tests (aged rows are `check_site`/audit rows:
`test_mcp_seam.py:632-646`, `test_mcp_operator_auth.py`), and TestCase transactions
isolate anyway. The existing `?tool=__list__` pin and the docs leak scans
(`FORBIDDEN_MARKERS` at `test_mcp_docs_page.py:63-83` — nothing there collides with
the new prose/link) stay green. Cosmetic: plan calls `:156` "a no-params request" —
it's `?page_size=2` (un-filtered, same effect).

---

## Checks against the mission's five headings

1. **W0 fidelity** — exact, no drops; one labeled addition (finding 9); admin toggle
   delivery blocked by finding 1.
2. **House conventions** — retention family, settings placement, report keys, view/
   template/url naming (`mcp_overview`/`mcp_overview.html` mirrors `mcp_docs`), lint
   scope `webapp/ src/`, no-migrations non-goal holds (constant + queries + settings
   only; no column anywhere) — all verified (findings 8, 9).
3. **Authorized test edits** — precise, complete collision set (finding 10); the only
   test-design gap is the admin-changelist blind spot (finding 1).
4. **Aggregation edge cases** — three fixture gaps (finding 4); error-family
   prefix-split IS in the test plan; pagination not needed on the page tables (bounded),
   API pagination covered by the `:156` edit.
5. **Waves + gates** — single-quote `bash -c` recipe with PIPESTATUS gotcha present in
   W3; W-order sane (aggregation+retention → page → API+admin+docs+edits together);
   ruff scope matches CLAUDE.md; both open questions carry standing defaults
   (§8.1 "default stands unless vetoed", §8.2 docstring-only default) — guardian not
   blocked. `mcp_service` untouched → its gate correctly not required.

## Amendments required before build (guardian: merge BLOCKED until 1 is amended)

1. Finding 1: replace the raw `?pings=1` admin mechanism with a param-consuming
   SimpleListFilter (or equivalent strip) + one real-changelist test assertion.
2. Finding 4: extend the W1 fixture (exactly-30d row, revoked token, expired token,
   ping-only token with total==0 pin).
3. Findings 2/3/5/6: correct the §4a mechanics notes, hoist the §4b `tool` parse note,
   specify `{% if user.is_staff %}` on the docs link.
