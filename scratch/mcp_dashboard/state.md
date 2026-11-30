# State — MCP dashboard + ping-free audit wave

## Objective
Ship three asks: /mcp/overview/ staff dashboard; ping-hidden-by-default everywhere +
7d purge; aggregation module. D1-D11 done-bar (see task instruction + plan.md REV 2).

## Scoreboard
- D1 PASS, D2 PASS, D3 PASS, D7 PASS, D8 PASS → 5/11.
- D4 D5 D6 D9 D10 D11 pending.

## Workstream queue
- [x] W1 — LANDED (ledger rows 3-5): 23P targeted, ruff clean, service 108P
      (one live-probe flake first run, green re-run + isolated). Invocation gotchas
      pinned: django workdir /app/webapp (pytest tests/...); mcp_service needs
      sh -c 'cd /app/mcp_service && pytest -q' (bare pytest from /app → 83 spurious
      async failures); ruff from /app.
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
