# Guardian ledger — MCP dashboard + ping-free audit wave (2026-11-30)

Objective: ship the three user asks — (1) `/mcp/overview/` staff dashboard (all MCP
users + tokens, usage per user/token, ping-free by default), (2) ping rows hidden by
default across dashboard/admin/usage-API + purged after 7d by the retention beat,
(3) aggregation module powering it all. Normative plan:
`scratch/mcp_dashboard/plan.md` REV 2. W0 decisions binding. Branch
`wave-42e-antibot-section`, commit per wave, NEVER push, NEVER touch EB/Railway.

Scoreboard: D1 ✓ D2 ✓ | D3 D4 D5 D6 D7 D8 D9 D10 D11 pending → 2/11 green.

Environment (intake 2026-11-30): django + mcp_service + postgres containers healthy;
redis + celery-worker DOWN (standing memory: django pytest gate passes with them
down — silent; gates here are pytest-only so no blocker). Hard rule logged: never two
concurrent pytest runs.

Interpretation note (recorded): "hand back at each wave gate" is served by in-run
wave-gate reports; the guardian runs to the done-bar (stop condition 1) and delivers
one comprehensive final handback — subagent runs cannot be resumed, and all work is
local commits on the wave branch (reversible).

---

| id | date | subject | verdict | evidence | directive |
|----|------|---------|---------|----------|-----------|
| 1 | 2026-11-30 | D1 — plan + W0 + both critiques + inventory read; ledger live | PASS | All four binding docs read in full (plan REV 2 753 lines, w0_decisions 3 decisions, critique_security 6 findings, critique_consistency 10 findings, inventory A–F + 8 flags); this ledger + `state.md` created | Proceed to D2 stamp |
| 2 | 2026-11-30 | D2 — approval recorded: verify REV 2 folds ALL three required amendments before stamping | PASS | (a) cons-F1 CRITICAL fix present: `PingToggleFilter(admin.SimpleListFilter)` full sketch §4a:330-364 incl. `expected_parameters()` consumption mechanics + REAL changelist test mandated §5:584-589 (200 not `?e=1` bounce, pings present, facet pins) + §9:713-716. (b) sec-F1 FOUR edits / SIX lines present §4b:409-430 — :91, :101, :130, :138, :156, :160 incl. the NEW :160 `?page_size=2&page=2` 422-geometry edit with mechanism; "assertions unchanged" shape stated; §7 risk 2 updated to "four edits / six request lines". (c) sec-F2 spec amendment present §4b:436-447 — `sync_api.yaml:2507-2537` params + one-clause first-class-sentence fix, x-admin-plane catalog-safety argument. Cross-check: ALL cons amendments-required items (1, 2, 3) folded — fixture extension §5:519-532 (exactly-30d IN, revoked, expired, ping-only total==0), mechanics corrections §4a:365-385, tool-parse hoist §4b:393-401, `{% if user.is_staff %}` docs link §2:185-194 + W2 absence test §5:576-578; ALL sec minors folded — F3 ordering/attribution §4c:487-499 + 91d pin, F4 validator §1:81-88 + §5:544-546, F6 preview both legs §4c:501-505 + §5:560-561 | Plan approved for build as-is; W1 may start. No plan edits required by guardian |

| 3 | 2026-11-30 | W1 gate — D3 aggregation module (red-first) | PASS | Red: `w1_red.txt` 2 collection errors (ImportError mcp_usage), nothing green-by-accident. Green: guardian re-ran `pytest tests/test_mcp_usage_aggregation.py tests/test_mcp_ping_purge.py -q` → **23 passed, EXIT=0**. Module `webapp/scraper/mcp_usage.py` reviewed line-by-line vs plan §3: exact 3-tuple, one grouped conditional-aggregation query per summary, 30d = conditional Count `gte` (never a WHERE), `ok` never standalone WHERE, ping exclusion anti-join on indexed tool, token-filter-first drilldown, Subquery last_error after token narrowing. Edge pins in test file: exactly-30d IN (`row_30d`, total_30d 6 vs total 7) ✓, ping-only token key PRESENT total==0 ✓, all-revoked user listed ✓, `tool_error:-32000`+`tool_error`→family collapse with raw classes preserved ✓, drift pin annotation==is_active biting on revoked/expired/expired-then-extended ✓, zero-call user/token survive ✓ | W1 code approved |
| 4 | 2026-11-30 | W1 gate — D7 retention 7d ping purge | PASS | Diff review: `RETENTION_DAYS_MCP_PING_ROWS` sibling-shape at settings.py directly after `..._MCP_TOOL_CALLS` (kill switch both legs documented); `_purge_mcp_ping_rows` verbatim sibling fold; placed BETWEEN sessions fold and `_purge_mcp_tool_calls` (sec-F3 attribution order, load-bearing docstring); preview `mcp_ping_rows_expired` with sibling days>0 guard. Test evidence: 8d ping purged/6d kept, 8d real KEPT, 89d real KEPT, 91d ping → `mcp_ping_rows_purged`=2 AND `mcp_tool_calls_purged`=0 (attribution pin), preview deletes nothing, kill switch BOTH legs =0, seam write POST `/api/mcp/usage/` stores `__list__` verbatim + hidden at aggregation layer (record-but-hide both legs) | W1 code approved |
| 5 | 2026-11-30 | W1 gate — D8 sentinel guard + cons-F7 reciprocity; ruff; one-off service gate | PASS | Validator `_reject_sentinel_tool_name` added to McpTool.name (regex untouched; lazy call-time import of PING_TOOL_NAMES — no circularity, single source of truth; test loop over tuple members = equality pin + regular-name control). Reciprocity: W1 exact-tuple test docstring names `mcp_service/tests/test_usage_d4.py`; middleware.py comment names `webapp/scraper/mcp_usage.py` — diff proven COMMENT-ONLY (0 non-comment changed lines). `ruff check webapp/ src/` EXIT=0. mcp_service one-off: first run 1F(`test_live_probe_upstream_reports_healthy_seam`)/107P — FLAKE: passes isolated and on full re-run **108P EXIT=0** with identical comment-only tree → environmental, not W1 | W1 committed |
