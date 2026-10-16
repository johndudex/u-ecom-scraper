# Wave-66: transport-rung inheritance + writer-window economics

**Status**: FINAL — Guardian gate **APPROVE** (ledger row 20, 2026-10-16; scope check clean:
zero tracked-file changes during planning). Fleet: E1/E2/E3 evidence → draft v1 → C1/C2/C3
critiques (all NEEDS REVISION, all blockers merged) → T1/T2/T3 test design (all READY, 0
blockers; anchors live-verified, every pinned test file GREEN pre-wave) → this v3.
RCA: ledger row 19 (prod job 1419). Awaiting user go for the build (TDD per plan).

**Critique-driven deltas v1→v2** (each traced to its critique):
- The 1419 dead-end re-attributed: the caller-side abort arms after a successful escalation
  salvage are **unguarded** (C1-B1) — the missing `if _esc is None:` guard is THE fix (F2a in
  v1's numbering is now F2's core); the snapshot-exception arm v1 named does not exist
  (C1-B1, C2-B2).
- F1's exit chain was phase-blind (PDP tier only) — split-tier (S17/crocs class) sites would
  ride the wrong discovery exit (C2-B1, C3-B2). Fix moved to the STAGING site.
- F2a's reserve must bind at the GRANT-time clamp (graph.py:3140) as well as invoke-time, and
  the implementation shape is pinned to "optional `reserve_s` param on `_invoke_agent_with_timeout`
  consumed by `_effective_timeout`, default 0.0" (C1-B2, C2-B3).
- F2d flipped DEFER → **RAISE NOW 16560/16920** per C3's ruling (rides the same-wave celery
  restart; tripwires recorded for the deferral alternative).
- Local e2e gains a step-0 proxy-zone reachability check; prod re-fire designated transport-e2e
  of record if local zones are dead (C3-B1 — local pool is ip_blacklisted per wave-54 memory).

## RCA recap (ledger row 19, prod job 1419)

Replacements.com baccarat listing FAILED 2026-10-16 after 3h30m with a finished, tester-proven
draft on disk and zero rows shipped. Two systemic causes, neither a captcha/akamai wall:

1. **Ladder-rung gap** — the probe won on `fingerprint_chrome_datacenter` (chrome TLS ×
   datacenter IP, 19s) but the generated scraper's ladder has exactly ONE TLS rung, hard-wired
   to the residential proxy (src/http_fetch.py:321-323, twin :429-433; `fetch_json` inherits via
   `create_fetch_text` :510). Site is path-sensitive: `/p/` PDPs pass at residential, the `/b/`
   listing challenges.
2. **Writer-window economics** — the WRITER-PROGRESS-ESCALATION window SUCCEEDED (parseable
   draft; success row "resuming the normal test ladder" printed at 08:09:25Z) yet the FINISHER
   started immediately after (447s = 1658 grant − 1211 consumed, a zero-gap handoff), timed out,
   and the tester got 0s → honest-cleanup FAIL.

**Root defect for (2), established by C1-B1 + C2-B2 against code**: two gaps compound.
(a) **Caller-side guard missing**: at webapp/agents/graph.py:8978-9059, `_wc_note`,
    `_notify_phase(job_id, "code_writer", "failed")` (:8984), the finisher arm (:8985-9005) and
    the human_approval arm (:9036-9059) sit at SIBLING indent with **no `_esc is None` /
    `_cw_dead` check** — the documented intent (:8974 "fall through to the usable-draft
    path — no return") is not implemented. A successful salvage still falls into the abort arms.
(b) **Escalation outer-try can None-out a success**: inside `_run_writer_progress_escalation`
    (:8099-8225), the persist calls (:8177-8178) sit inside the outer try BEFORE classification,
    and the success row (:8197-8201) itself logs via `_log_event_row` — any raise at or after
    the success row (e.g. `_log_event_row`, or a future unwrapped persist) reaches the OUTER
    except (:8220-8225) → `return None` → the unguarded abort arms. The snapshot try/except is
    contained (:8204-8218 swallows, falls to `return result` :8219). T2 verified both log
    helpers are exception-swallowed in prod today (`_persist_agent_logs` :12273-12319 also
    tolerates `messages=[]`), so 1419's exact raiser identity stays a build-time SessionLog
    pull — **the fix must cover the general arm regardless** (parseable draft on disk after the
    window → salvage, whatever raised).

**Evidence corrections absorbed (E2, verified by C1-A10)**: the escalation grant is
`2 × _writer_invoke_timeout()` (2×1800 in prod, `AGENT_INVOKE_TIMEOUT=1800` via .env) clamped
through `_effective_timeout` (graph.py:3140-3146) — row 19's "min(2×2700,…)" parenthetical is
wrong (Guardian to annotate; observed 1658s correct). 2700 (`WRITER_MAX_TIMEOUT`) is the
activity-extension ceiling. `CELERY_TASK_SOFT_TIME_LIMIT` is env-tunable
(settings.py:175-178) but baked into the Celery decorator at import (tasks.py:1286-1287,
:1433-1439) → worker restart required.

## Fix faces

### F1 — the fingerprint tier inherits the probe's measured exit (staging-site decision + closure read)

- **Closure read** (src/http_fetch.py): in both hard-wire sites (:316-324, :429-434):
  `exit_tier = os.environ.get("SCRAPER_FINGERPRINT_TIER_EXIT") or os.environ.get("SCRAPER_PROXY_TIER") or "residential"`,
  whitelisted to `{"datacenter", "residential"}` (anything else → "residential") BEFORE calling
  `get_proxy_dict`/`get_max_retries`/`get_cooldown` — never an unknown name (src/proxy.py:98
  silently falls back to datacenter; the env-built config carries ONLY
  provider/datacenter/residential keys). Per-call read (strictly more robust than factory-time;
  no template writes the env post-factory — C1-A8).
- **Staging-site phase decision** (C2-B1 + C3-B2, mechanics T1-verified): the precedence chain
  above reads the PDP's tier only — wrong for split-identity sites (S17/crocs class: listing
  proven residential, PDP datacenter). CONFIRMED: `SCRAPER_PROXY_TIER` is PDP-only at BOTH
  staging sites today (run_execution `_stealth_env` :421-431 stages recipe.proxy_tier;
  `SCRAPER_DISCOVERY_PROXY_TIER` only when it differs; shell_tools :613-652 mirrors). So the
  staging layer sets the explicit var from the recipe, and the closure's `SCRAPER_PROXY_TIER`
  fallback is just the un-staged safety net:
  - `run_execution.py` `_stealth_env` and `shell_tools.py` tester staging: stage
    `SCRAPER_FINGERPRINT_TIER_EXIT` = `recipe.discovery_proxy_tier` for navigation-class jobs
    (input_mode navigation/list_page/search_term), else `recipe.proxy_tier`.
  - **MUST — omit when unset** (T3 constraint): if the recipe tier is empty/absent, do NOT stage
    the key at all (never an empty string). test_wave15:645 is an EXACT-dict assert; staging a
    new key unconditionally kills it.
  - **MUST — defer to a pre-set process env** (T1 design gap): staging checks
    `os.environ` first and skips when the operator already set the var — the execution lane
    merges `env.update(env_overrides)` over ambient container env (scraper_runner.py:565-566),
    so an unconditional staged value would CLOBBER the operator kill switch and break the
    rollback contract. Recommended shape (T1): shared helper `_staged_fingerprint_exit_env(state)`
    next to `_stealth_env`, consumed by both lanes; `_stealth_env`'s output feeds all execution
    lanes (:1734/:1746/:1856-1858) — fixing it covers everything.
  - Kill switch = operator-set container env, highest precedence via the deferral above.
    **Rollback staging note (C2-A4)**: the override must be set on BOTH services (celery +
    browser-service) or the lanes diverge. No collision risk: compose sets no SCRAPER_* vars on
    any service; the var name is greenfield (zero occurrences today).
- **Re-word inventory (three sites — C2-A2)**: http_fetch.py:42-50 docstring, :317-319 comment,
  **:268-271** (`_ladder_clients`: "Rides the residential proxy when one is configured"), plus
  the writer brief (webapp/agents/subagents.py ≈4676-4705; pinned tokens verified present).
  Brief re-word must RETAIN the pinned
  tokens ("TLS-impersonated", "curl_cffi", "src/http_fetch" — test_wave28:193-200) and MUST be
  conditional on the draft actually using the shared ladder: **shopify-platform drafts' phase-1
  `fetch_with_retry` (templates/shopify_scraper.py:187-211) has no fingerprint rung at all**
  (items DO inherit via `create_fetch_json`) — record as wave-66b MUST-NOTE; the re-worded brief
  either conditions on template or explicitly excludes shopify-platform (C2-A1).
- **Phase-2 exit-flip pre-commit (C3-A1)**: on datacenter-proven sites, PDP fingerprint fetches
  move from proven-residential to datacenter. Pre-committed interpretation: a phase-2 PDP
  failure at the datacenter exit is an HONEST FAIL (or kill-switch arm), NOT a wave-66 bug;
  per-phase exits (discovery/PDP split inside the ladder) = wave-66b follow-up if prod shows
  PDP losses.
- Zero ladder-index changes: `resolve_tiers` composition, `tiers_total`, `min_tier_floor`
  untouched. Cost net-favorable (C3-A2): datacenter = 3 retries/10s cooldown vs residential
  2/30s → fully-failed fingerprint attempt-set gets CHEAPER; DISCOVERY_DEADLINE_SECONDS=300
  bounds any extra failing exit.
- Scope guards: probe ladder untouched (has all 6 TLS rungs). No template discovery changes.
  `templates/http_navigation_scraper.py:293-295` and playwright/ssr readers of
  SCRAPER_PROXY_TIER are coherent ("PDP-proven exit") — no semantic collision (C2 task-1).

### F2 — writer-window economics: never spend the tester's window, never abort past a salvage

- **F2a — reserve the tester floor in the last-chance windows.** `reserve_s` ALREADY exists on
  `_invoke_agent_with_timeout` (graph.py:3641, wave-56b F6b) but is JOIN-ONLY today
  (:3756-3758 → :3766) — this fix THREADS it; do not double-add the signature param (T3/T2).
  Shape (pinned, C2-B3 + T2 design decision D1): `_effective_timeout` (graph.py:3507-3537;
  exactly 2 call sites) gains a trailing `reserve_s=0.0` keyword consumed in the remaining math
  (`remaining = jd − now − JOB_BUDGET_FINALIZE_MARGIN − reserve_s`); the invoke clamp (:3670)
  passes its `reserve_s` through; the grant clamp (:3142) passes `TESTER_WINDOW_FLOOR_S`. The
  finisher invoke (:8036-8044 — requests a FIXED 1800, `allow_activity_extension=False`) and
  the escalation invoke (:8166-8174) pass `reserve_s=TESTER_WINDOW_FLOOR_S`. Subtract-at-
  call-site REJECTED (T2): misplaces the named clamp reason and double-counts at the grant
  clamp. Default 0.0 keeps every other phase's clamp byte-identical (site_analyzer/product_
  analyzer/tester untouched); `_writer_post_death_timeout` (:2798-2827) already reserves
  inline. Absolute 900s reserve, NOT conditional (C3
  ruling: the conditional variant skips the reserve exactly in the binding band — a trap).
  Band effects: no band flips would-be-COMPLETED into FAILED; doomed tails die ~800s cheaper
  with a cleaner audit trail. Below-floor exhaustion surfaces through the EXISTING zero-refusal
  gate (:3680-3689) → named `BudgetRefused` — MUST-NOT 3 needs no new machinery (tests assert
  "budget" in reason, not exact wording; F2a-5's RED is a clean assert failure, not TypeError,
  because the param already exists and is silently join-only today).
- **F2b — escalation: ANY post-invoke failure must not discard a parseable draft** (re-spec'd
  per C1-B1 + C2-B2). Success criterion: draft on disk parses after the window → salvage (FM
  snapshot + `freeze_good_draft` + ledger reset + fall to test ladder). Mechanics: hoist the
  parse-verify + salvage decision AHEAD of `_persist_agent_logs`/`_log_writer_embed_row`
  (:8177-8178), and/or re-verify `draft_parses` inside the outer except (:8220-8225) before
  returning None. Keep the ENTRY parse gate (:8119-8120 — refuses to spend the window on an
  already-broken draft) unchanged; only the POST-window classification changes (C1-A4). New
  tests must pin `_persist_agent_logs` tolerates `messages=[]` salvage results (C1-A3).
- **F2c — the caller-side guard (THE 1419 fix).** Wrap the abort arms (:8978-9059) in
  `if _esc is None:` (implementing the :8974 documented intent), covering ALL THREE arms:
  `_wc_note` (:8978-8983 — referenced ONLY inside the abort arms :9001/:9034/:9048, safe to
  move wholesale), the :8984 `_notify_phase(failed)` (moves inside the guard — phase telemetry
  must not report code_writer failed on a salvaged run), the finisher arm (:8985-9036), AND
  the human_approval arm (:9037-9059 — interactive jobs must not interrupt after a salvage;
  today it interrupts with `interrupt_reason="code_writer_wall_clock"` :9047) (C1-B1
  fix-instruction 1). The salvage branch (`if _esc is not None:` :8959-8974) resets BOTH
  ledgers (`writer_wall_clock_timeouts=0` :8967, `writer_recursion_deaths=0` :8968) — F2c tests
  assert both as "clean ledgers". On the guarded/salvaged path the node's healthy exit is
  `Command(goto="code_tester", update=...)` (:9356) — behavioral tests must expect a Command,
  not a dict. Non-salvage arms must stay byte-identical (F2c-4 GREEN guards: strike-2 finisher
  → cleanup with "burned its writer window twice", latched early-exit, interactive →
  human_approval). Returning None from a gated finisher routes to cleanup (:9029-9036) — the
  opposite of intent (C2-A3). The gate lives at the skip_approvals latch site; the no-draft-arm
  repair finisher (:8776-8799) is parseable-axis-exclusive and needs no second gate (verified,
  C2-A3). Latch-pin `count("_run_draft_finisher(") == 2` survives — call sites :8796/:9005, the
  guard adds no call site (C2-A3; v1's "2+1" re-pin was mis-aimed).
- **F2d — task-budget raise: SHIP IT (C3 ruling).** Railway env
  `CELERY_TASK_SOFT_TIME_LIMIT=16560` + `CELERY_TASK_TIME_LIMIT=16920` (keep the +360 finalize
  delta) set BEFORE the wave-66 deploy; mirror in local `docker-compose.override.yml` so e2e
  exercises the prod bound. Rationale: full 1419 replay with F2a's reserve needs 14,413s →
  16,560 completes it WITH execution (+27.8% worst case); rides the same-wave celery restart
  (mandatory anyway for ladder parity); guards re-derived as surviving (wall-clock guards
  untouched — deadman 15-min, active-silence 90-min, WRITER cap 2700, strike ledgers, latches;
  stacked-window max ~23,100s still exceeds the limit so runaway still dies honestly); the
  raise mostly converts hard mid-flight kills into graceful finalizes (mid-execution soft-limit
  arm already ships COMPLETED-partial via finalize_from_artifacts, row-gated — C3-A6). No test
  pins the exact value: the only invariants are `>= 12,660`, `soft < hard`, and the
  tasks↔settings read identity (tests/test_wave22_task_limits_wiring.py:41-89,
  tests/test_execution_wall_clock_extension.py:126-147 — T3 ran both GREEN; 16560/16920
  satisfies every one). One new config test (F2d-1, T2): assert
  `settings.CELERY_TASK_TIME_LIMIT − settings.CELERY_TASK_SOFT_TIME_LIMIT == 360` — survives
  both the defaults and the env pair; no exact-value pin (env-configured settings are
  indistinguishable from defaults inside the test process). Settings.py DEFAULTS stay 12960/
  13320 — the raise lives in Railway env + docker-compose.override.yml (T2 OQ2). Rollback =
  unset env + restart.
  **Deferral tripwires (if the user overrules)**: any job finalizing FAILED with a frozen
  parseable draft + pc=0 + certified-unexecuted shape; ≥2 within 14 days; flagship replay
  needing manual re-fire to execute. Any one fires → raise.
- Loop-safety (C1-A11): salvage cannot loop — escalation once/job (`writer_escalation_used`),
  finisher once/job (`writer_finisher_attempted`), test looping capped by
  `test_retry_count ≤ MAX_TEST_RETRIES=2` independently of the strike ledger,
  same-draft re-tests capped by `test_retest_count` + noop gate. BudgetRefused stays honest and
  excluded from fast-fail vocabulary (MUST-NOT 3 verified satisfiable, C1-A12).

### F3 — cheap enabler for the data-href/expansion class (skills only, no machinery)

Extend `.opencode/skills/navigation-patterns/SKILL.md` "Data Attributes on Cards" (:134-143)
with a "## Learned:" section. Size discipline is SELF-imposed: `append_learned`
(src/skills_store.py:265-295) enforces NO size cap — the ≤1,500 limit is the RENDER contract
(`render_learned_sections` cap=1500, newest=2, :187-213; live math: the current newest-2
sections total 2,709 chars so only the newest renders today — after the append the F3 section
becomes newest and renders iff ≤1,500). Content rules (C3-A4 + T1 test 21):
- **Trigger is strictly conditional** — the fleet-wide guardrail is the phrasing, not a size
  cap: apply ONLY "when `a[href]` yields zero matching anchors". An unconditional data-* hint
  would steer writers on EVERY healthy site to prefer data attributes over hrefs.
- Content: obfuscated link tiles (data-href/data-url/data-product-url/data-link — wave-36
  dyson.in precedent, tests/fixtures/wave36_baseline/403/draft.py:273-277); pattern/category-index
  URLs (`/c/{id}`) are expansion seeds, not items — expand to item URLs under a bounded deadline
  (1419: 150s `_expanding` guard); write discovered URLs to the checkpoint before expansion.
- Verified: writer reaches the content via `load_skill` (progressive disclosure;
  tools/__init__.py:48-49, blurb at subagents.py:860-866); no test pins that section's content.
Template-machinery generalization = **wave-66b** (9 BREAK-file blast radius, E3 bucket 4).
Build phase also verifies (read-only) that prod's FM captured 1419's learning.

## MUST-NOT

1. No intake-semantics change (wave-37/40/55/57/65 domains untouched).
2. Wave-52 zombie latch, wave-53 watchdog/deadman/park, wave-56b join-extension-floor semantics
   byte-identical (pins verified: test_wave30_zombie_refusal_telemetry, test_wave53_frozen_child_deadman,
   test_wave53_provider_dead_parking, test_wave56b_extension_floor).
3. `BudgetRefused` stays a NAMED refusal, never a synthetic death
   (webapp/tests/test_wave30_writer_window.py:341-357); reserve-driven refusals surface through
   the same named gate (C2-A6 — new sibling pin: below-floor finisher/escalation refusal is
   BudgetRefused, never WallClockTimeout).
4. Probe ladder + census tests untouched (test_probe_ladder_full_rungs).
5. **No template discovery/`_extract_item_links` changes in wave-66** — enforced procedurally by
   commit-scope check at review time (E3 bucket 4 lists the 9 BREAK files; C2-A8).
6. No new tier names reach `get_proxy_dict` unwhitelisted (src/proxy.py:98 trap).
7. proxy.json / credentials never committed; EB never-commit list stands.
8. Deploy order: **django+celery BEFORE browser-service**; this wave the browser-service rebuild
   is REQUIRED for execution — `/scrape` imports `/app/src/http_fetch.py` from the IMAGE
   (browser_service/Dockerfile:49 COPYs src/; server.py:1965-1978 stages per-run to private
   /tmp; Railway has no binds). Celery image carries the same src (main Dockerfile:19) — both
   must redeploy in the same wave or tester and executor run different ladders. **E2E adds a
   post-deploy version-marker assertion on both images** (C2-A5) — a cached browser-service
   image silently splits ladders.
9. C1 shadow-tree precondition, verified read-only before e2e: `/app/workspace/src/` on prod
   volumes can feed the WRITER a stale http_fetch.py as context even though runtime imports are
   image-borne. If present, flag deletion as a user-approved prod op (sweep pin exists:
   test_wave55_workspace_src_sweep).
10. Salvage never reads `scraper_draft-rejected.py` (wave-60 sidecar) — the salvage consumes the
    draft of record only (C2-A7; sibling pin in test_wave60_draft_sidecar.py).

## Test matrix (TDD — RED first; specs merged from T1/T2, all anchors live-verified)

Harness shapes: transport = duck-typed `_FakeConfig`/`_FakeSession`/`_FakeResponse` +
monkeypatched `ProxyConfig`/Session/curl (tests/test_http_fetch_module.py:28-98), extended with
a `_RecordingConfig` that records the tier arg of `get_proxy_dict`/`get_max_retries`/`get_cooldown`
(base fakes return constants — same-tier retries/cooldown is unobservable without recording);
graph = FakeAgent + patched module attrs (tests/test_wave30_draft_finisher.py:55-101 clone);
windows = webapp/tests conventions (`g` alias, webapp/pytest.ini — NO django.setup boilerplate
there). New files: `tests/test_wave66_fingerprint_exit.py`,
`tests/test_wave66_salvage_guard.py` (+ additions to existing files).
**Run recipe gotcha (T1)**: targeted runs are
`docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/<file> -q'`
(plain exec fails: workdir is /app/webapp, settings unimportable); webapp/tests files run
`cd /app/webapp && pytest tests/<file>`. Pre-wave: every named file 100% GREEN
(T1: 18/10/27; T2: 9/17/11/18/39/20; T3: all audit batches — zero failures).

**F1 — tests/test_wave66_fingerprint_exit.py (T1, 21 specs).** Transport
(`TestFingerprintExitTier`, min_tier_floor=3 to slice the ladder to the fingerprint rung):
exit defaults residential when env unset (GREEN-lock, byte-identical legacy); staged
`SCRAPER_FINGERPRINT_TIER_EXIT=datacenter` moves the rung — proxy/proxies/retries/cooldown ALL
datacenter (RED); unstaged `SCRAPER_PROXY_TIER=datacenter` is the fallback (RED); explicit
exit beats the fallback; unknown values ("socks5","fingerprint","residential x") NEVER reach
get_proxy_dict → residential (MUST-NOT 6 GREEN-lock); empty-string exit falls through the
chain; **per-call env read** — setenv between two calls on one closure flips the exit (RED,
discriminates factory-time reads); resolve_tiers composition + tiers_total == 4 unchanged
(GREEN-lock); floor-lock phase-2 lands on the staged exit (RED); hard-walk 403×3 escalates to
the staged exit (RED); fetch_json inherits the staged exit through create_fetch_text (RED;
walks 403s — noted: fetch_json's min_tier_floor :528 does NOT propagate to the inner
fetch_text, leave untouched, T1 OQ5). Staging (`TestFingerprintExitStaging` over
`_stealth_env`): navigation-class stages the DISCOVERY tier (split-tier recipe → residential,
NOT the PDP datacenter — the C2-B1 case, RED); parametrized over navigation/list_page/
search_term; PDP-class (url_list) stages the PDP tier (RED); unset tiers omit the key (MUST);
**operator kill-switch deferral** — pre-set process env → staging omits the key (RED,
design-pinning, T1 #16); legacy staging keys untouched (GREEN-lock). Tester lane
(`TestShellToolsFingerprintExitStaging`): source-pin that shell_tools stages the exit reusing
the discovery-tier path (RED). Writer brief (`TestWriterBriefConditional`): pinned tokens
survive the re-word (GREEN-guard); shopify-platform briefs exclude the unconditional ladder
sentence (RED, mechanism per OQ5: platform key or template-conditional).

**F2 — tests/test_wave66_salvage_guard.py + additions (T2 specs).**
F2a: reserve-math siblings in TestEffectiveTimeoutMath — `_effective_timeout(900, NOW+2000,
NOW, reserve_s=900) == (740, ...)` (RED TypeError), exhaustion → `(0.0, "budget...")` (RED),
no-deadline passthrough ignores reserve (RED), signature default 0.0 latch; below-floor
`_invoke_agent_with_timeout(..., reserve_s=TESTER_WINDOW_FLOOR_S)` with 1000s left →
`_error_class == "BudgetRefused"`, never WallClockTimeout (RED, clean assert failure — in
webapp/tests/test_wave30_writer_window.py TestBudgetRefusal); finisher passes the reserve with
timeout still FIXED 1800 + no extension (shape (i), RED — in test_wave30_draft_finisher.py,
with the R5 fake updates); escalation invoke passes the reserve (RED); grant clamp
`_deadline(2000) → win == 2000−360−900 == 740` and `_deadline(900) → None` (both RED).
F2b (all drive `_run_writer_progress_escalation` directly — it has NO existing behavioral
harness): salvage when `_persist_agent_logs` raises post-invoke (PRIMARY general arm, RED);
parametrized salvage when `_log_writer_embed_row`/`_log_event_row` raise (RED); incomplete
invocation with parseable draft salvages (RED, plan-literal parse-only criterion — OQ1: if
completed-only is chosen, this flips to assert None and the draft-changed variant promotes);
`_persist_agent_logs` tolerates messages=[]/error shapes (GREEN pin, C1-A3 verified TRUE).
F2c: source pin — the strike-2 arm slice contains `if _esc is None:` AFTER the escalation
call, with notify-failed, finisher call, and human_approval goto all positioned inside the
guard, and both ledger resets present in the salvage branch (RED, message cites prod 1419);
behavioral full-node drive of `_invoke_code_writer` (skip_approvals, ~15 enumerated seam
patches, T2 F2c-2): finisher NEVER invoked, no "failed" notify, `Command.goto == "code_tester"`,
both ledgers 0, escalation latch stamped, exactly 1 writer build, FM snapshot written (RED —
today: finisher runs, "failed" fires, goto == "cleanup"); interactive variant never reaches
human_approval (RED); **GREEN guards**: non-salvage strike-2 arms stay byte-identical (Variant A
finisher→cleanup + error_message, Variant B latched early-exit, Variant C → human_approval
interrupt); salvage consumes the draft of record, never `scraper_draft-rejected.py`
(MUST-NOT 10 sibling, GREEN pin). F2d: `soft − hard == 360` delta test (GREEN, survives both
configs).

Implementer judgment calls (from the fleet, frozen here): OQ1 F2b scope — parse-only salvage
is the plan of record (incomplete-invocation arm reclassifies); OQ2 F2d defaults stay, env
raises; OQ3 below-floor reason wording stays generic ("budget" in reason); OQ4 F2c behavioral
drive may degrade to seam-list-minus-tail-noops if brittle, but wave-66 does NOT ship with
source pins only for F2c; OQ5 shopify-exclusion mechanism + stable post-reword token chosen at
implementation; staging helper extraction recommended (changes only test-18 pinned tokens).

## Definitive re-pin table (C2-B3, corrected + verified by T3/T2 — every row's file run GREEN pre-wave)

| Test | Disposition |
|---|---|
| tests/test_http_fetch_module.py:234-247 | GREEN (default=residential) + NEW hard-walk datacenter sibling |
| tests/test_http_fetch_module.py:249-259 | GREEN + NEW floor-lock datacenter sibling |
| tests/test_http_fetch_module.py:228-232 impersonate + TestResolveTiers :101-128 | GREEN (resolve_tiers untouched) |
| tests/test_wave28_fingerprint_strategy.py:69-77 | GREEN + NEW datacenter-derivation sibling |
| tests/test_wave28_fingerprint_strategy.py:193-200 | GREEN-guard + NEW re-word siblings in the wave-66 file (brief block ≈4676-4705) |
| tests/test_wave15_proxy_parity.py | GREEN — CONDITIONAL on the omit-when-unset staging rule (:645 exact-dict assert) |
| tests/test_wave17_s17_s20_recipe_tiers.py:236-294 | GREEN (membership-style asserts survive the added key) + NEW staging siblings |
| tests/test_wave58_writer_convergence.py:146-179 | ASSERTION-REWRITE (all four asserts → `_far_deadline(20_000)`) + NEW reserve-band sibling (`_far_deadline(600)` → None) |
| tests/test_wave30_draft_finisher.py:145-177 | **ASSERTION-REWRITE** — both rigid fakes gain trailing `reserve_s=0.0`; existing asserts unchanged; F2a-6 is the asserting sibling |
| tests/test_wave30_draft_finisher.py:284-346 (+348-350) | GREEN (order pins; count==2 latch survives — guard adds no call site) |
| tests/test_wave22_job_budget.py:48-78 | GREEN (3-positional, default 0.0) + NEW reserve-math siblings F2a-1..4 |
| tests/test_wave40_writer_progress_escalation.py:62-75 (flag-on grant + gate-signal) | **ASSERTION-REWRITE ×2 — TABLE GAP found by T2** (600s-out asserts die under the grant reserve; truthy arms → `_deadline(20_000)`) |
| tests/test_wave40_writer_progress_escalation.py:86-94 | ASSERTION-REWRITE (→ `_deadline(2_000)`, `win == 740`, keep it a true clamp test) |
| tests/test_wave40_writer_progress_escalation.py:78-83, 97-165 | GREEN (None-stays-None; source pins survive the guard) + NEW F2b/F2c tests |
| webapp/tests/test_wave30_writer_window.py:340-357 | GREEN + NEW below-floor BudgetRefused sibling (F2a-5) |
| tests/test_wave60_draft_sidecar.py | GREEN + NEW salvage-sidecar sibling (F2c-5) |
| tests/test_execution_wall_clock_extension.py + tests/test_wave22_task_limits_wiring.py | GREEN under F2d (`>=12660` / `soft<hard` / tasks↔settings identity only — verified; T3 hunt addition) |
| tests/test_wave56b_extension_floor.py, test_wave56_tester_clock_floor.py, test_wave22_writer_timeout_accounting.py, test_iteration_economics.py, test_dagster_renderer.py, test_wave63_exec_budget.py:88-120 | GREEN (T2/T3 verified; join path untouched — reserve_s already existed there) |
| tests/test_artifact_fix_coverage.py:69 rigid fake | GREEN (site_analyzer invoke site — no reserve passed there; T3 hunt addition) |

## e2e plan (local, ≤2 concurrent; C3-B1 revised)

0. **Step 0 — zone reachability**: from the browser-service container, probe both proxy exits
   (datacenter + residential). Local pools are ip_blacklisted per wave-54 memory — if dead:
   local e2e degrades to (a) the transport/kill-switch behavioral tests (no network), (b)
   royaldesign as a direct-tier no-regression control WITH an explicit tier-stamp log assertion
   (pc≈40 alone does NOT prove which exit the fingerprint rung rode), and (c) **the prod re-fire
   (user-fired) is the transport e2e of record**.
1. **Flagship** (zones alive, or prod): replacements baccarat `/b/002-800087` (1419 shape) —
   probe fingerprint_chrome_datacenter → recipe → staged exit → discovery passes the 403 wall.
   Bar: tester certifies; rows toward ~200; honest SCOPE-SHORTFALL if catalog smaller.
2. **Control**: royaldesign — fingerprint rides residential byte-identically; pc≈40.
3. Wall-clock watch: writer windows/escalation/finisher/tester timing; **no UNEXPECTED
   BudgetRefused — refusals permitted only below the reserve floor, each named in the log**
   (C3-A3 rewording).
4. Re-drive check (C1-A6): a certified-but-unexecuted tail must re-fire cleanly — verify
   `SCRAPER_CHECKPOINT_REUSE` + FM snapshot + `check_tracker` skips actually reach execution
   (the job itself still finalizes honestly; the re-drive is the completion path).
5. Deploy: EB sync → user merges → Railway env (F2d) BEFORE deploy → django+celery →
   browser-service (image rebuild) → **post-deploy version-marker assertion on both images** →
   user re-fires prod flagship.

## Rollback

F1: operator sets `SCRAPER_FINGERPRINT_TIER_EXIT=residential` on BOTH services (no redeploy);
F2: revert commits (each sub-fix independently revertible; no migrations);
F2d: unset the two Railway env vars + worker restart;
F3: skills content only.
(Env vars are not commit-level settings changes, but are documented here per C3.)

## Acceptance bars

1. Targeted suites green (F1/F2 new + re-pin table dispositions) + lint clean (webapp/ src/ only).
2. Full gate: baseline re-derived at gate time; known-reds baseline-identical; zero new names.
3. Local e2e per revised plan (≤2 concurrent); honest verdicts to the ledger.
4. Forensic item answered IN the status header (SessionLog pull: confirm the outer-except arm;
   per C1-B1 the plan does NOT promise a snapshot arm exists).
5. Guardian verdict + ledger row; memory update.
