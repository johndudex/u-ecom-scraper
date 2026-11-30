# State — MCP dashboard + ping-free audit wave

## Objective
Ship three asks: /mcp/overview/ staff dashboard; ping-hidden-by-default everywhere +
7d purge; aggregation module. D1-D11 done-bar (see task instruction + plan.md REV 2).

## Scoreboard
- D1 D2 D3 D4 D7 D8 PASS → 6/11.
- D5 D6 D9 D10 D11 pending (all land in W3 + final gates).

## Workstream queue
- [x] W1 — LANDED a3ad583 (ledger rows 3-5)
- [x] W2 — LANDED 315a9c9 (ledger row 6): 46P guardian re-run, ruff clean
- [>] W3 — usage API include_pings + hoisted tool parse; PingToggleFilter +
      McpToolCallAdmin.get_queryset; docs/spec amendments (scratch plan §3/§5.2,
      sync_api.yaml:2507-2537, mcp_docs already has sentence from W2 — verify no
      duplication); FOUR edits/SIX lines in test_mcp_admin_api_usage_audit.py
      (:91 :101 :130 :138 :156 :160 — append include_pings=true, assertions
      unchanged); test_mcp_ping_visibility_defaults.py red-first (unit + REAL
      changelist: 200 not ?e=1 bounce, facet pins); then D10 full gate + D11 e2e
- [ ] W2 — page + views + links (urls.py, views.mcp_overview, mcp_overview.html,
      sidebar staff link, docs §6 gated link; test_mcp_overview_page.py red-first) → commit
- [ ] W3 — API param + admin filter + docs/spec + flagged edits (usage_list include_pings
      + hoisted tool parse, PingToggleFilter + get_queryset, plan.md §3/§5.2 + sync_api.yaml
      + mcp_docs.html sentence/link, FOUR edits/SIX lines in test_mcp_admin_api_usage_audit.py,
      test_mcp_ping_visibility_defaults.py red-first) → commit
- [ ] D10 — full django gate EXIT=0 (single-quoted bash -c; judge by summary line;
      reconcile delta from 6375P) + ruff + secrets sweep
- [ ] D11 — e2e-ish verification: seed fixture → aggregate → render page as staff →
      run purge → verify math; EB steps written (push = human's)

## Cycle log
- 2026-11-30 intake: 4 docs read, D1/D2 stamped (ledger rows 1-2). Env healthy
  (redis/worker down — pytest gates unaffected). W1 delegation next.

## Constraints (binding)
RED-first no exceptions; never two concurrent pytest; existing tests untouched except
the FOUR authorized edits/SIX lines; mcp_service comment-only touch (any code change →
stop + hand back); commit trailer Co-Authored-By: Claude Code <noreply@anthropic.com>;
never push; no builds needed.
