# Wave-68 Plan: Runtime per-agent LLM model config (Django-editable, no restart)

**Status:** v2 — mapper evidence (3 deep-dives) + critic fleet (3 adversarial reviews: 7/10, 6/10, 6/10) applied. Awaiting user review. Not built.
**Goal:** Choose which LLM model each agent uses from Django admin, effective within seconds (next agent build — no worker restart), current env-selected models visible as defaults, all models routed through the existing LiteLLM proxy, and telemetry that makes model A/B comparisons honest.
**Non-goals this wave:** admin-editable temperatures/timeouts/retries (follow-up wave — same seam makes it mechanical), per-job model pinning, dollar-cost dashboards (tokens only), prompt changes, playground multi-run benchmarking.

---

## 0. Critic verdicts (what changed from v1)

- **Restart-free core UNBROKEN (critic 1, 7/10):** no missed caches; events-container isolation clean; graph compile-cache safe. MAJOR fixes adopted: F1 (retry-ladder behavior change — v1 is now explicitly behavior-preserving), F2 (litellm-row-with-routing-off raised hard — now env-fallthrough), F3 (utility-small latency contracts — field-map split out), F4 (context-budget coupling — disclosed + empirically caught by new telemetry).
- **Evaluation telemetry rebuilt (critic 3, 6/10):** v1's report had survivorship bias (dead invocations wrote no model row) and multiply-attributed job outcomes. v2: universal `[MODEL]` row (success AND dead, `ok=` flag), `requested` stamped at the client, homogeneous-job-only grouping with minimum sample.
- **Integration details fixed (critic 2, 6/10):** `effective=` now has a real source (stamped on the client in `get_llm` — the old `result.model_used` source was fiction, written nowhere); audit table CUT in favor of Django's built-in LogEntry; save_model old-value trap avoided; registry scoped against the 2 playground choices that KeyError today; canary skip keyed on provider not prefix.

## 1. Current state (mapper-verified, file:line)

- 8 LLM react agents built fresh per node-run through ONE builder `_build_agent` (`webapp/agents/subagents.py:1353-1505`); `get_llm` (`webapp/agents/llm.py:769-849`) constructs a fresh client per call; the compiled-graph lru_cache (`webapp/scraper/services.py:48-60`) freezes topology, not models. **Rule: never hoist agent construction to graph-build time.**
- Model resolution today: 7 agents hardcode `get_main_llm` → `ZAI_MAIN_MODEL` (`subagents.py:1462` → `llm.py:857`, no retry_cfg, no timeout — the fast global ladder, `llm.py:274-276`); `code-writer` resolves `CODE_WRITER_MODEL` lazily via `AGENT_MODEL_SETTINGS` (`subagents.py:87-89, 1444-1460`) and is the only agent on the override branch (stretched retry ladder `subagents.py:193` + per-agent timeout).
- Retry/timeout facts (critic-1 verified): `_AGENT_RETRY_OVERRIDES` (`subagents.py:193`) is populated for all 8 stems but consumed ONLY on the override branch — its docstring ("EVERY react agent rides the stretched spread") is stale; timeouts: only `code-writer` has one, others get `LLM_REQUEST_TIMEOUT=300` (`settings.py:445`) — identical for main-model and override branches.
- `django.core.cache` is LocMemCache per-process (no `CACHES` setting) — cross-process config MUST NOT use it. Live proof-of-bug: `micro_lane.py:37-39` heartbeat (set by micro worker, read by dispatcher) can never be seen cross-process → wave-67 micro lane cannot activate (fix in scope, D9). DB-read-at-call-time is the MaintenanceLock-proven pattern (`models.py:910-941`; workers read it per dispatch, `tasks.py:1356`).
- LiteLLM = remote HTTPS proxy (`LITELLM_BASE_URL`, default `https://llm.johnjf.xyz/v1`, `settings.py:336`) used via `ChatOpenAI` base_url swap (`llm.py:377-397`); ids `litellm/<name>` (prefix configurable via `LITELLM_MODEL_PREFIXES`, stripped client-side); routing requires `LITELLM_ENABLED` + `LITELLM_API_KEY` else `get_llm` RAISES with no retry (`llm.py:802-815`); litellm-routed calls force streaming (`llm.py:833-835`); breaker (per-process, threshold 4, `llm_breaker.py:36-46`) falls back `LITELLM_FALLBACK_MODEL`→`ZAI_MAIN_MODEL` (`llm.py:400-424`) — **default LITELLM_FALLBACK_MODEL="" silently routes to the incumbent after 4 failures, contaminating any A/B** (settings.py:338-340 comment says the opposite of the code).
- Telemetry today: `[MODEL]` SessionLog row per agent invoke (`graph.py:12868-12892`) reads `result.model_used` — **written nowhere** — falls back to `response_metadata.model_name`, which streaming calls don't guarantee; row silently skipped when empty. Zero token capture. Dead invocations write a `dead_invocation` ToolCallLog row and RETURN before the `[MODEL]` block (`graph.py:12866`).
- Utility LLM consumers (all via `get_small_llm`, all on the main worker queue, zero bypasses): url judge (`nodes/url_judge.py:122`), captcha classifier (`tools/probe_tools.py:283`), **field-map adapter (`tasks.py:2195` — designed one-shot 20s budget, returns {} on any failure)**, field discovery (`src/field_discovery.py:237`), nav-traversal ×2 (`experimental/nav_traversal/traversal.py:1490,1587`).
- Writer canary `_writer_window_gate` probes Z.AI direct with `ZAI_MAIN_MODEL` regardless of the writer's actual model (`graph.py:2965, 9022`); its return only ends a wait loop; BudgetRefused comes from `_effective_timeout` clamp (`graph.py:3536-3560`), unaffected by the gate.
- Playground choices include `browser_traverse` and `scraper_analyzer` — neither is in `AGENT_PROMPT_MAP` → bare dict index `subagents.py:1362` KeyErrors the playground task TODAY (`models.py:759-768`, `tasks.py:6308`).
- Outcomes for slicing: ScrapeJob `status/product_count/error_message/duration_seconds/site_name/notes/created_via/input_mode/page_type/platform/scraping_method` (`models.py:114-296`); Step per-phase times; SessionLog retention **7 days failed / 90 days completed** (`retention.py:80-81,163`).

## 2. Design (v2)

### D1 — Storage: one row per agent, 10 keys, no custom audit table

`AgentModelConfig` (new, `webapp/scraper/models.py`, admin in `webapp/scraper/admin.py`):
- `agent` — CharField unique, `choices=` from a module-level frozenset registry (callable choices, so future keys aren't import-frozen into forms). **Keys:** the 8 prompt stems (`site-analyzer`, `product-analyzer`, `nav-skill-review`, `code-writer`, `code-tester`, `cleanup`, `skill-learner`, `dagster-converter`) + `field-map` + `utility-small` (the remaining 4 small consumers). `browser-traverse`/`scraper-analyzer` are explicitly OUT (not LLM react agents) — and the playground's KeyError on them gets a friendly validation error instead (D10).
- `model` — CharField blank="" (blank = follow env). The exact string that would be passed today: plain (`glm-5.3-flash`) or prefixed (`litellm/standardcompute`). Admin input gets a `<datalist>` populated by one GET `{LITELLM_BASE_URL}/models` (graceful empty on any failure — LiteLLM owns the catalog; typos stop failing hours later).
- `enabled` — BooleanField default False (False = row visible/editable but resolution follows env).
- `notes`, `updated_at`, `updated_by` (FK, SET_NULL).
- **No custom event table** (critic-3 cut): Django admin's built-in LogEntry already records who/when per change for every admin path including `list_editable` and deletes.

### D2 — Resolution: DB read at agent-build time; never raise; explicitly behavior-preserving

```
resolve_agent_model(agent_key) -> (model, source)
  0. AGENT_MODEL_CONFIG_ENABLED=0 env  →  skip to 3 (deploy parachute)
  1. .filter(agent=key, enabled=True).values_list("model", flat=True).first()   (try/except → WARNING log, step 3)
  2. row value stripped non-empty:
       - litellm-prefixed (via llm._is_litellm_model helpers — prefixes configurable) AND routing unavailable → WARNING [MODEL-CONFIG] row + step 3 (never raise at build)
       - else → (value, "admin")
  3. env: CODE_WRITER_MODEL (code-writer) / ZAI_SMALL_MODEL (field-map, utility-small) / ZAI_MAIN_MODEL (others) → (env, "env")
  4. "glm-5-turbo" hard default (mirrors today's ""-coercion)
```
No cache, no select_for_update (single-row read vs single-row UPDATE; Postgres MVCC + READ COMMITTED make torn reads impossible — rationale goes in the model docstring). Wired at exactly two seams:
- `_build_agent` (`subagents.py:1444-1462`): **behavior-preserving** — non-writer stems get `retry_cfg=None` + no per-agent timeout (identical to today's main-model branch); only `code-writer` keeps its existing overrides. Wiring all 8 stems onto the stretched ladder is a DECLARED follow-up, not a side effect (critic-1 F1).
- `get_small_llm` (`llm.py:853-870`): resolves `field-map`/`utility-small` once per construct.
Build log line (`subagents.py:1475`) logs the resolved `(model, source)` — not the stale `_model_override or ZAI_MAIN_MODEL`.

### D3 — Semantics: effective at next agent build; documented, not pinned

An admin flip applies to subsequent node-runs (mid-job = subsequent phases). Per-invoke `[MODEL]` rows keep attribution exact per phase; the report's homogeneous-job filter (D6) handles mixed jobs. Per-job pinning deliberately deferred. Admin help text states it.

### D4 — Admin: CRUD + validation + honest Test + escape hatches

- `AgentModelConfigAdmin`: list (`agent`, `model`, `enabled`, computed read-only "effective now" column showing live env-resolved model + source — **this is where your current models are visible without drift**), `list_editable` on model/enabled (Django 5.x saves per-row via save_model inside atomic — audit intact), standard delete (LogEntry covers it).
- `save_model` re-fetches the old row before `super()` so change messages carry true old→new (form.instance arrives pre-mutated — critic-2 F3).
- Validation warnings (never blockers, labeled "as seen from the web service — worker env may differ"): enabled with blank model; litellm-prefixed while routing unavailable (delegates to the SAME `_is_litellm_model` helpers, strip-normalized first); `field-map`/`utility-small` set to a litellm model (latency-contract warning — the field-map leg is a designed 20s one-shot, critic-1 F3); code-writer set to a likely-small-context model (help-text disclosure of the 180k input budget — no per-model context data is available without LiteLLM `/model/info`, so this is disclosed, not validated).
- **Test action (replaces the 1-token ping):** one call through the real `get_llm(model=resolved)` path — streaming=True, one dummy bound tool, prompt demanding a tool call (~200 output tokens); asserts a tool_call arrived + first-chunk latency. Catches the real failure modes (proxy 400 on tools=, streaming instability) before jobs are burned. Help text states it runs in the web process (breaker/env parity with workers not proven by it).
- Admin actions: **"Disable selected"** and **"Revert selected to env"** (clear model + enabled=False) — one-gesture rollback; select-all+revert = fleet-wide revert.
- Env kill-switch `AGENT_MODEL_CONFIG_ENABLED=0` short-circuits resolution to env (works even when admin is unreachable).

### D5 — Seed: migration 0052 creates all 10 rows enabled=False, model=""

RunPython `get_or_create` (0019 idiom), reverse=noop. Every agent then shows its CURRENT env model in the "effective now" column — existing setup visible in Django, zero snapshot drift. Registry-vs-seed drift is bounded: missing row → env path; the registry completeness test special-cases the 2 non-`AGENT_PROMPT_MAP` keys.

### D6 — Telemetry: the A/B measurement, rebuilt per critics

1. **Client-stamped model identity (the keystone fix):** `get_llm` stamps `requested_model` (config/env string) and `effective_model` (post-breaker, already computed at `llm.py:820-842`) as client attributes; `ClassifiedRetryChatOpenAI._generate/_stream` also stamps `requested_model` into the returned AIMessage's `response_metadata` (survives to `_persist_agent_logs`' existing metadata fallback). `result.model_used` fiction removed.
2. **Universal `[MODEL]` row (success AND failure):** the per-invoke row now also fires on the dead-invocation/wall-clock path (`graph.py:12866` early-return moved below the emission), content key=value: `requested= source= effective= ok=0|1 swapped=0|1 agent= tokens_in= tokens_out= llm_calls=`. `swapped=1` when effective≠requested (breaker fallback visibility). Token usage accumulated on the client from `usage_metadata` in `_generate/_stream` (the interception point that already sees every call).
3. **Report page (read-only admin, `get_urls` precedent `admin.py:312-327`):** groups by (agent, requested model) — **homogeneous jobs only** per agent (all of that agent's rows in the job share one requested value AND requested==effective throughout); shows excluded/mixed-job counts, breaks out per `site_name`, greys groups under 3 jobs, states in the header: tokens-not-dollars, and the retention bound (failed-job rows purge at 7 days — export or conclude A/Bs within the week). Legacy pre-upgrade `[MODEL]` rows (bare free-text) parse via positional fallback.
4. `field-map`/`utility-small` are configurable but produce no `[MODEL]` rows in v1 (utility consumers don't invoke react agents) — stated on the rows' help text; telemetry for them is a follow-up.

### D7 — Canary skip keyed on PROVIDER, not prefix

`_writer_window_gate` (single caller `graph.py:9022`) skips when `_provider_for(effective_writer_model)[0]` ≠ the Z.AI base URL — a plain non-main Z.AI model keeps the gate (it probes the right provider family), any litellm model skips it. Verified safe: gate return only ends a wait loop; BudgetRefused lives in `_effective_timeout` (untouched); skipping also removes up to 600s of gate sleep from the job deadline.

### D8 — Declared non-changes + comment corrections

Breaker/fallback mechanics unchanged (per-process breaker; env-controlled fallbacks). **Disclosed:** default `LITELLM_FALLBACK_MODEL=""` silently completes a litellm experiment on the incumbent after 4 failures — admin help + report's `swapped=` marker expose it, and the stale `settings.py:338-340` comment gets corrected; recommend `LITELLM_FALLBACK_MODEL=none`-equivalent posture during A/B windows. `v__` patch stays global/model-blind. Streaming: litellm-routed analysis lanes will force-stream with the global 240s no-chunk watchdog (writer keeps its 300s) — stated. `_AGENT_RETRY_OVERRIDES` docstring corrected to match reality (override-branch-only).

### D9 — Bonus fix (wave-67 bug, in scope): micro-lane heartbeat LocMem trap

RCA complete (`docs/plans/wave68-bonus-bugfixes-rca-plan.md`, Part A): CONFIRMED but **moot today** — no heartbeat setter exists yet (Stage-3 owns it) AND LocMem makes writes invisible to all three reader containers. Routing fails safe (degrades to main); the rescue arm fails unsafe under partial activation. Fix refined by RCA: `_RedisSetnxStore` moves to neutral `scraper/redis_store.py` + a plain `set(key, value, ex=timeout)` (NOT setnx — heartbeat is last-writer-wins), reader wires the currently-dead `MICRO_HEARTBEAT_FRESH_S` into freshness enforcement. RCA also found a **live prod instance** of the same class (tester-skips /health gauge stuck at 0 since wave-33, `browser_http.py:528`) — fixed in the same batch (A4 there).

### D10 — Bonus fix: playground dead-choice guard

RCA complete (`docs/plans/wave68-bonus-bugfixes-rca-plan.md`, Part B): CONFIRMED — and escalated: `browser_traverse` is the **default-selected** dropdown option (Run with defaults = guaranteed KeyError), docs/testing_guide.md §5 instructs users into the other dead choice, and `scraper_analyzer` is a true regression (worked Jun 26 → Jul 22, broke at `a66e33f` when the node went deterministic). Job fail-fasts with a cryptic error (not a hang). Fix refined: computed playable allowlist (`AGENT_PROMPT_MAP ∩ AGENT_CHOICES`) in views POST + task-level net, template cleanup (default → site_analyzer, drop ghost prompts/iterations), testing_guide §5 rewrite, and the systemic one-line cross-map invariant test. Restore-as-playable rejected for both (RCA rationale).

## 3. Build order (TDD, red-first per item)

1. D9 micro-lane Redis heartbeat (ships the wave-67 bug fix first — smallest, unblocks).
2. `AgentModelConfig` + registry + choices + migration 0052 seed (0051 was taken by wave-68-bonus's AgentPlayground choices prune) (+ tests: registry completeness, seed idempotency).
3. `resolve_agent_model` (+ tests: admin override, env fallthrough, disabled/missing row, DB error→env WARNING, litellm-routing-off→env, kill-switch, blank coercion; behavior-preservation test asserting retry_cfg/timeouts for non-writer stems).
4. Wire `_build_agent` + `get_small_llm`; build-log line (+ per-agent resolution tests; utility consumers unaffected when rows disabled).
5. D10 playground guard (+ test).
6. D6.1 client stamps (+ tests: requested/effective attrs, response_metadata stamp, breaker-swap marking).
7. D6.2 universal `[MODEL]` row incl. dead path (+ tests: ok=0 on dead invocation, key=value parse, swapped flag, token accumulation).
8. D4 admin (+ tests: save_model old→new message, actions, warnings incl. litellm-routing and latency-contract arms, Test smoke with bound tool).
9. D7 canary provider-skip (+ test on the predicate).
10. D6.3 report page (+ tests: homogeneous filter, mixed-job exclusion counting, per-site grouping, min-sample grey, legacy-row parse).
11. Full gate (`ruff check webapp/ src/` + pytest) baseline-identical; e2e: enable one litellm model on a low-risk agent (e.g. `nav-skill-review`), fire one job, verify `[MODEL]` row + report attribution + `swapped` behavior, revert to env.

## 4. Decisions taken on the plan's open questions (supersede v1)

- Q1 → split: `field-map` separate from `utility-small` (incompatible latency contracts).
- Q2 → tokens fold into the universal `[MODEL]` row (one parse, one row per invoke).
- Q3 → canary skip keyed on provider (D7), skip-arm safe vs BudgetRefused (verified).
- Q4 → YES env kill-switch `AGENT_MODEL_CONFIG_ENABLED` (D2/D4).
- Q5 → report in admin for v1 (single operator); dashboard promotion later if wanted.

## 5. Risks / rollbacks

- Instant rollback per row (`enabled=False`), per-selection (admin action), fleet-wide (select-all + revert), or absolute (env kill-switch). No restart at any point.
- A/B contamination modes are now visible rather than silent: breaker fallback (`swapped=1`), mixed-model jobs (excluded count), survivorship (ok=0 rows), incumbent-fallback default (`LITELLM_FALLBACK_MODEL` disclosure).
- Small-context writer experiment: hard 400s remain possible (no per-model context data available v1) — but dead-invocation rows make it visible on the first job instead of after 10.
- No new dependencies, no compose changes, no worker restart; deploy = django+celery before browser-service (standing rule).
