# Wave-68 Plan: Runtime per-agent LLM model config (Django-editable, no restart)

**Status:** v3 — full replan per user direction (2026-10-18): user-approved build + e2e. Critic fleet round 2 (3 lenses: wiring 6/10, telemetry+admin 6/10, e2e 5/10) folded in; every load-bearing claim re-verified against the pinned container (langchain-openai 1.6.2 / langchain-core 1.6.3) and the user's live LiteLLM proxy (litellm.env). D9/D10 already shipped in wave-68-bonus (80a345a..4b27b9b).
**Goal:** Choose which LLM model each agent uses from Django admin, effective at next agent build (no restart), current env-selected models visible as defaults, models routable through a LiteLLM proxy, and telemetry that makes model A/B comparisons honest.
**Non-goals this wave:** admin-editable temperatures/timeouts/retries (follow-up — same seam makes it mechanical); putting all 8 stems on the stretched retry ladder (DECLARED NEXT WAVE, behind the same admin surface — not a side effect here); per-job model pinning; dollar-cost dashboards; prompt changes.

---

## 0. What round-2 critique changed from v2

- **Wiring (6/10):** v2's D2 branch rewrite as written would silently ship the stretched ladder to all 8 stems (`_AGENT_RETRY_OVERRIDES` is populated for every stem, subagents.py:188; resolution returns a truthy model for every stem). v3 pins the exact branch expression (D2) + a per-stem retry/timeout preservation test. Writer is ALWAYS on the override branch today (settings.py:329 `CODE_WRITER_MODEL ... or "glm-5-turbo"` is truthy even unset).
- **Token capture was dead-on-arrival:** `langchain-openai` auto-enables `stream_usage` ONLY when no custom base_url is set (base.py:889-909, wheel-verified 1.6.2); `get_llm` always sets `openai_api_base` (llm.py:823) → NO usage chunk on any streamed lane (all litellm calls are forced-streamed llm.py:833-835; the writer lane streams too). v2's client-side accumulation ALSO double-counted on same-client re-invokes (budget auto-extend graph.py:4123-4124; writer fix loops 7653-7657/7779-7783). v3: `stream_usage=True` when streaming (env parachute `LLM_STREAM_USAGE=0`) + tokens summed per-invoke from `result["messages"]` (D6.2). Live canary step verifies both providers accept `stream_options` (a 400 there kills every streaming call).
- **Test action would false-FAIL both available models** (both are reasoning models — measured: 64-token budget fully consumed by reasoning, zero tool calls; GLM@200 OK, DeepSeek forms calls even @64). v3: max_tokens≥1024, pass = tool_calls non-empty OR finish_reason=="stop", `timeout=60` on the Test's get_llm (the classified ladder sleeps up to ~195s on transients), reasoning-token split displayed.
- **E2e readiness (5/10):** v2's e2e stalled at step one — worker litellm route (`llm.johnjf.xyz/v1` default; `.env` sets no BASE_URL) is a different key-scope and 402-dead today; **django service has NO LITELLM_* env at all** (verified docker-compose.yml:35-80 vs 107-109) → Test action/datalist dead in the web process. Dead-model drill expectation corrected: a typo id → 403 `key_model_access_denied` → `PermissionDeniedError` ∈ `_CALLER_BUG_ERRORS` (llm.py:46-52) → re-raised with ZERO retries, breaker never trips, no swap. Tail agents skip on known-site rescrapes — e2e needs a never-scraped listing URL. Full checklist in §6.
- **Telemetry mechanics (6/10):** dead-invocation channel was unspecified — v3 routes identity through `agent._model_identity` (stamped at the `_embed_stats` precedent, subagents.py:1502) injected onto `result` at `_invoke_agent_with_timeout`'s four result points + async twin, read by `_persist_agent_logs` at ONE seam (12 persist call sites stay untouched). `swapped=` semantics corrected: effective_model is fixed per client at construction — swapped=1 means "client built while breaker tripped", per-phase visibility only. skill-learner persists nothing today (`run_skill_learning` discards the result, tasks.py:6373-6379) — v3 adds its [MODEL] emission. Report: group by the SessionLog.agent COLUMN, aggregate multi-invoke per (job,agent), legacy-litellm rows bucket separately (stripped names don't string-match), mandatory 7d `job__created_at` window (SessionLog is the biggest table; indexed only on job+seq).

## 1. Current state (mapper+critic-verified, file:line)

- 8 LLM react agents built fresh per node-run through ONE builder `_build_agent` (subagents.py:1353-1505); `get_llm` (llm.py:769-849) constructs a fresh client per call; compiled-graph lru_cache (services.py:48-60) freezes topology, not models. **Rule: never hoist agent construction to graph-build time.**
- Model resolution today: 7 agents take `get_main_llm` → `ZAI_MAIN_MODEL` (fast global ladder, no retry_cfg/timeout — llm.py:274-276); `code-writer` resolves `CODE_WRITER_MODEL` via `AGENT_MODEL_SETTINGS` (subagents.py:87-89, 1444-1460) and is the ONLY agent on the override branch — stretched ladder (subagents.py:183-188) + per-agent timeout + streaming. The `_agent_retry_overrides` docstring (:169-179, "EVERY react agent rides the stretched spread") is FALSE vs implementation — wave-52's job-521 product_analyzer protection was never delivered; correction in D8, delivery declared next wave.
- `_persist_agent_logs(state, result, agent_name, config)` (graph.py:~12802; 12 call sites incl. nodes/navigate_skill_review.py:115) — `result` is a plain dict; the existing `getattr(result, "model_used", None)` (graph.py:12871) can never hit. Dead invocations write a `dead_invocation` ToolCallLog row and RETURN at :12866 before the [MODEL] block; a wall-clock death writes BOTH `wall_clock_timeout` and `dead_invocation` rows today (:12815-12860 — pre-existing doubling; the new emission must stay single).
- `stream_usage` fact (wheel-verified, 1.6.2): auto-enabled only with default OpenAI base_url (base.py:889-909, 1242-1259, 1273-1275); with a custom base_url and no explicit `stream_usage=True`, no `stream_options.include_usage` is sent → no usage chunk → NO `usage_metadata`. `usage_metadata.output_tokens` INCLUDES reasoning tokens (completion_tokens_details.reasoning_tokens → output_token_details.reasoning, base.py:3621/3634-3641).
- LiteLLM routing (llm.py:352-424): ids `litellm/<name>` (prefix configurable, stripped client-side); routing requires `LITELLM_ENABLED` + `LITELLM_API_KEY` else `get_llm` RAISES no-retry (:809-815); litellm calls force streaming (:833-835); breaker per-process threshold 4 cooldown 60s (llm_breaker.py:36-46); fallback `LITELLM_FALLBACK_MODEL` → default "" → `ZAI_MAIN_MODEL`; literal `none` (case-insensitive) = no-swap (:418-420). Health-class failures (timeout/conn/5xx/generic APIError) feed the breaker; `PermissionDeniedError`-class raises re-raised unretried and UNRECORDED (:46-52, 751-759) — typo'd model ids never trip the breaker.
- User's proxy (litellm.env, live-verified): url `https://litellm-production-fa.../` (append `/v1` for the SDK), two models `openrouter/z-ai/glm-5.3-flash` + `openrouter/deepseek/deepseek-v4.1-flash`, both reasoning models; streaming+tools verified PASS on both (well-formed tool_calls across deltas; usage on final chunk with `stream_options.include_usage` incl. `reasoning_tokens` + per-call cost); max_input 1.31M/1.05M; key is llm_api_routes-only (proxy admin/spend endpoints 403 — proof is client-side only); key allowlist rejects unknown models with 403. The key never gets committed (litellm.env now in .gitignore) or echoed.
- Compose (verified): celery-worker has `LITELLM_BASE_URL/API_KEY/ENABLED` (:107-109, default `https://llm.johnjf.xyz/v1`); django (:35-80) has NONE. `.env` sets only `LITELLM_API_KEY`. Railway django env needs separate verification at deploy time (not checkable from repo).
- Utility consumers via `get_small_llm` (llm.py:853-870): url judge (nodes/url_judge.py:122), captcha classifier (tools/probe_tools.py:283), field-map adapter (tasks.py:2167 — designed 20s one-shot, bare-except → {}), field discovery (src/field_discovery.py:237, default timeout 20), nav-traversal ×2 (experimental/nav_traversal/traversal.py:1490,1587). Key→site mapping: `field-map` = tasks.py:2167 ONLY; `utility-small` = the rest.
- Writer canary `_writer_window_gate(job_id)` (graph.py:3006; single caller graph.py:9022) probes Z.AI direct with `ZAI_MAIN_MODEL` regardless of the writer's model (:2960ish `_writer_canary_payload`); return only ends a wait loop; BudgetRefused comes from `_effective_timeout` (:3536-3560, untouched).
- Outcomes/retention: ScrapeJob `status/product_count/error_message/duration_seconds/site_name/...` (models.py:114-296) NEVER purged; SessionLog 7d failed-group only (`_PURGEABLE_FAILED_GROUP`, retention.py:76) — captcha/akamai/parked rows persist; failed-job [MODEL] content vanishes at 7d (anchored completed_at).
- [wave-68-bonus shipped] scraper/redis_store.py exists; migration **0051 taken** (next = 0052); playground cross-map invariant test shipped; `AGENT_CHOICES` pruned to the 6 playable agents (models.py:759-768).

## 2. Design (v3)

### D1 — Storage: one row per agent, 10 keys, no custom audit table

`AgentModelConfig` (webapp/scraper/models.py; admin in webapp/scraper/admin.py):
- `agent` CharField unique, `choices=` callable over a **literal frozenset registry in scraper/models.py** (NO import of agents.* — import-safety verified both directions; sync pinned by a function-level-import test, precedent tests/test_playground_agent_choices.py). **Keys:** 8 prompt stems (`site-analyzer`, `product-analyzer`, `nav-skill-review`, `code-writer`, `code-tester`, `cleanup`, `skill-learner`, `dagster-converter`) + `field-map` + `utility-small`.
- `model` CharField blank="" (= follow env). Exact string passed to get_llm: plain (`glm-5.3-flash`) or prefixed (`litellm/openrouter/deepseek/deepseek-v4.1-flash`). `clean()` REJECTS whitespace (validation error — keeps the report's whitespace-split parse sound; "/" in ids is then a non-issue).
- `enabled` BooleanField default False (False = row visible, resolution follows env).
- `notes`, `updated_at`, `updated_by` (FK, SET_NULL). No custom event table — Django LogEntry covers audit incl. list_editable (verified Django 5.2 saves per-row via save_model+log_change in a transaction).

### D2 — Resolution: DB read at agent-build time; never raise; explicitly behavior-preserving

```
resolve_agent_model(agent_key) -> (model, source)
  0. AGENT_MODEL_CONFIG_ENABLED=0 env  → skip to 3 (deploy parachute; arming it = env change + celery restart — say so)
  1. .filter(agent=key, enabled=True).values_list("model", flat=True).first()   (try/except → WARNING, step 3)
  2. value stripped non-empty:
       - litellm-prefixed AND routing unavailable → WARNING [MODEL-CONFIG] + step 3 (never raise at build)
       - else → (value, "admin")
  3. env: CODE_WRITER_MODEL (code-writer) / ZAI_SMALL_MODEL (field-map, utility-small) / ZAI_MAIN_MODEL (others) → (env, "env")
     (env values are NOT litellm-guarded — only DB rows are; a litellm-prefixed env CODE_WRITER_MODEL with routing off still raises at get_llm, as today)
  4. "glm-5-turbo" hard default
```
No cache, no select_for_update (single-row read vs UPDATE; Postgres MVCC — rationale in model docstring). Wired at exactly two seams:

**`_build_agent` (subagents.py:1444-1462) — the exact expression (blocker-B1 fix):**
```python
_model, _source = resolve_agent_model(prompt_stem)
if prompt_stem == "code-writer" or _source == "admin":
    llm = get_llm(
        model=_model, temperature=temperature,
        timeout=_AGENT_LLM_TIMEOUTS.get(prompt_stem),
        retry_cfg=_AGENT_RETRY_OVERRIDES.get(prompt_stem) if prompt_stem == "code-writer" else None,
        streaming=True if _writer_streams else None,
    )
else:
    llm = get_main_llm(temperature, streaming=True if _writer_streams else None)
```
The inner `retry_cfg ... if prompt_stem == "code-writer"` gate is MANDATORY (`.get()` returns the stretched dict for every stem). `_writer_streams`/`_no_chunk_timeout_override` (:1452, :1463-1470) untouched. Non-writer admin-overridden agents get `retry_cfg=None` + no per-agent timeout (identical to today's main-branch) — the preservation test asserts `_effective_retry_cfg(client)["transient_max"] == 2` for an admin-row non-writer vs `== 4` for code-writer, and timeout None vs 600. Stamp `agent._model_identity = {"requested": _model, "effective": <client's>, "source": _source}` at the `_embed_stats` precedent (:1502). Build log line (:1472-1479) logs resolved `(model, source)`.

**`get_small_llm` (llm.py:853-870):** resolves `field-map`/`utility-small` once per construct. Acceptable hot-path cost (single indexed row); keep OUT of query-count test assertions. Field-map flips also get stamped into the existing [FIELD-MAP] audit blob (`_persist_field_mapping`, tasks.py:2212+) — its silent-{} failure mode otherwise leaves zero model trace.

### D3 — Semantics: effective at next agent build; documented, not pinned

An admin flip applies to subsequent node-runs (mid-job = subsequent phases). Per-invoke [MODEL] rows keep attribution exact; the report's homogeneous filter handles mixed jobs. Admin help text states it.

### D4 — Admin: CRUD + validation + honest Test + escape hatches

- `AgentModelConfigAdmin`: `ordering=("agent",)`, `search_fields=("agent","model","notes")`, `list_display_links=("agent",)` (list_editable members must not be links), `readonly_fields=("updated_at","updated_by")`, list (`agent`, `model`+`enabled` list_editable, computed **"effective now (web process)"** column — per-render compute, rows prefetched once per changelist (avoid N+1), labeled web-process-view), `save_model` stamps `updated_by` + re-fetches old row for true old→new change messages.
- Warnings (never blockers, labeled "as seen from the web process — worker env may differ"): enabled+blank model; litellm-prefixed while routing unavailable (same `_is_litellm_model` helpers); `field-map`/`utility-small` on a litellm model (20s-latency contract); enabled litellm row + empty `LITELLM_FALLBACK_MODEL` → "this arm silently completes on the incumbent after 4 breaker failures; set `LITELLM_FALLBACK_MODEL=none` for a hard stop"; a `get_llm` RuntimeError (:809-815) in the Test action renders as the NAMED diagnosis "litellm routing unavailable in the web process", not a generic failure.
- **Test action:** one call through real `get_llm(model=resolved)` — streaming=True, one dummy bound tool, prompt demanding a tool call, **max_tokens=1024** (measured floor: GLM drowns at 64, OK at 200-1024; both models are reasoning models), **timeout=60**, pass = tool_calls non-empty OR finish_reason=="stop", display first-chunk latency + reasoning-token split. Runs in the web process (breaker/env parity with workers not proven by it — help text).
- Admin actions: **"Disable selected"**, **"Revert selected to env"** (clear model + enabled=False); select-all+revert = fleet rollback. Env kill-switch `AGENT_MODEL_CONFIG_ENABLED=0` short-circuits resolution (arming = env change + celery restart — deploy parachute, not instant).
- Datalist (`GET {LITELLM_BASE_URL}/models`, verified live): fetched ONLY inside `render_change_form` (never changelist/delete/history); graceful empty on any failure.

### D5 — Seed: migration 0052 creates all 10 rows enabled=False, model=""

RunPython `get_or_create` via `apps.get_model("scraper","AgentModelConfig")`, 10 keys inlined, reverse=noop, + seed↔registry consistency test. Every agent then shows its current env model in "effective now" — zero snapshot drift.

### D6 — Telemetry: the A/B measurement

1. **Identity channel (one seam):** `ClassifiedRetryChatOpenAI` declares `_model_identity: dict|None = PrivateAttr(default=None)` (next to `_breaker_name`, llm.py:619); `get_llm` sets `{"requested", "effective"}` at :820-846 (best-effort setattr on the kill-switch path — pydantic 2.14 accepts, verified). `_build_agent` adds `source` (D2). `_invoke_agent_with_timeout` copies `getattr(agent, "_model_identity", None)` onto `result["_model_identity"]` at its FOUR result points (BudgetRefused ~:3722, exception boxes :3757/:3765, wall-clock ~:3822) + the async twin (~:3463/:3504 region). `_persist_agent_logs` reads `result.get("_model_identity")` — covers success AND every dead shape; the 12 call sites stay untouched. The `result.model_used` fiction is DELETED; no per-message response_metadata stamping (the existing fallback reads only `model_name` — claim dropped, don't "restore" it).
2. **`stream_usage=True` in get_llm base_kwargs whenever the effective client streams** + env parachute `LLM_STREAM_USAGE=0`. Without it every streamed lane reports no tokens (base_url kills the auto-enable); with it providers send the usage chunk (both verified live). E2e step 0 canaries both routes accept `stream_options` (a 400 kills every streaming call).
3. **Universal `[MODEL]` row (success AND dead):** dead-path early-return (:12866) moves below the emission; SINGLE emission (don't inherit the wall-clock doubling). Canonical format, whitespace-free values, keys parsed unordered:
   `[MODEL] requested=<id> source=admin|env|legacy effective=<id|na> ok=0|1 swapped=0|1 agent=<stem> ladder=default|stretched llm_calls=<n|na> tokens_in=<n|na> tokens_out=<n|na> tokens_reasoning=<n|na>`
   - Tokens/llm_calls summed **per-invoke from `result["messages"]`** (sum `usage_metadata` over AI messages; count AI messages; na on dead rows) — per-invoke by construction, no client state, immune to same-client re-invoke double-count. `ladder=` records which retry ladder the arm rode (the next wave's ladder roll-out must not silently muddy a running A/B).
   - `swapped=1` when effective≠requested. SEMANTICS (help + report legend): effective is fixed per client at construction — swapped=1 = "this invoke's client was BUILT while the breaker was tripped" (per-phase visibility; mid-invoke trips never re-route). `llm_calls` = successful AI messages (classified-retry attempts inside one call count once).
4. **skill-learner persist:** `run_skill_learning` captures the discarded result (tasks.py:6373-6379) and calls `_persist_agent_logs` (job_id in scope) — today it is the one agent with NO row ever. Playground runs (no job_id) stay unpersisted — disclosed.
5. **Report page (read-only admin, get_urls precedent admin.py:312-327):** rows parsed `content.startswith("[MODEL] ")` → whitespace tokens → `k=v` partition on first "="; token without "=" → legacy row → `requested=<rest> source=legacy effective=<rest> ok=1 swapped=0 tokens=na` (ok=1 is an ASSUMPTION — legacy rows only wrote on success; stated). Grouped by (agent, requested) with agent taken from the SessionLog.agent COLUMN (not the content token); per (job,agent) multi-invokes AGGREGATED first (sum tokens, count invokes); **homogeneous jobs only** (one requested AND requested==effective throughout); mixed/excluded counted; per-site breakout; groups under 3 jobs greyed; legacy-litellm stripped-name rows bucketed separately (never string-matched against prefixed values); MANDATORY `job__created_at` window default 7d (biggest table, indexed job+seq only). Header: tokens-not-dollars; **tokens_out includes reasoning burn** (tokens_reasoning= separates it); retention wording per §1 (failed-group rows purge at 7d — ScrapeJob/site/duration survive).
6. `field-map`/`utility-small`: configurable, no [MODEL] rows in v1 (stamped into [FIELD-MAP] instead) — help-text stated.

### D7 — Canary skip keyed on PROVIDER, not prefix

`_writer_window_gate` skips when `_provider_for(effective_writer_model)[0]` ≠ the Z.AI base URL. Plumbing (was unwireable in v2): single caller (graph.py:9022) reads `getattr(agent, "_model_identity", None)` and passes it in; predicate unchanged. Post-breaker-swap effective==Z.AI → gate correctly re-arms. Gate return only ends a wait loop; BudgetRefused lives in `_effective_timeout` (untouched).

### D8 — Declared non-changes + comment corrections

Breaker/fallback mechanics unchanged. `settings.py:338-340` stale comment corrected; `_agent_retry_overrides` docstring (:169-179) corrected to override-branch-only reality. `LITELLM_FALLBACK_MODEL=none` is the literal hard-stop posture for A/B windows. `v__` patch stays global/model-blind (reasoning_content is never extracted by langchain-openai 1.6.2 — never reaches additional_kwargs, request history, tool-args, or content — benign through this stack; Test action is the tripwire). Litellm-routed analysis lanes force-stream with the 240s no-chunk watchdog (writer keeps 300s) — stated. **Next wave (declared):** all stems onto the stretched ladder behind the same admin surface, with `ladder=` telemetry already in place.

### D9/D10 — SHIPPED in wave-68-bonus (80a345a, 7251b09, bd184ae, 4b27b9b)

micro-lane heartbeat raw-Redis + tester-skip gauge live fix; playground dead-choice guards + cross-map invariant. RCA: docs/plans/wave68-bonus-bugfixes-rca-plan.md. Removed from build order.

## 3. Build order (TDD, red-first per item)

1. `stream_usage=True` + `LLM_STREAM_USAGE` parachute in get_llm (+ test: streamed fake call's final chunk carries usage_metadata; parachute off → absent).
2. `AgentModelConfig` + literal frozenset registry + callable choices + migration 0052 seed (+ registry completeness vs AGENT_PROMPT_MAP via function-level import; seed idempotency + consistency; whitespace-rejecting clean()).
3. `resolve_agent_model` (+ tests: admin override, env fallthrough, disabled/missing row, DB error→env WARNING, litellm-row+routing-off→env, kill-switch, blank coercion).
4. Wire `_build_agent` (exact D2 expression) + `get_small_llm` + `agent._model_identity` stamp + build-log line. **The behavior-preservation test is the wave's first red test:** per-stem effective retry_cfg (`transient_max` 2 vs 4) + timeout (None vs 600) + writer keeps `_writer_streams`/no-chunk override.
5. D6.1 identity channel: PrivateAttr + get_llm stamp + `_invoke_agent_with_timeout` result injection (4 points + async twin) (+ tests per shape).
6. D6.2/3 universal [MODEL] row: dead-path emission move (single), messages-sum tokens, format, skill-learner persist, [FIELD-MAP] stamp (+ tests: ok=0 dead row, legacy parse, swapped, token sums incl. tokens_reasoning, no double row on wall-clock).
7. D4 admin (+ tests: save_model old→new, actions, all warning arms, Test smoke with bound tool @1024/timeout=60, named 809-815 diagnosis, datalist change-form-only).
8. D7 canary provider-skip (+ predicate test; caller plumbing).
9. D6.5 report page (+ tests: homogeneous filter, aggregation, mixed-exclusion counts, legacy + legacy-litellm buckets, 7d window).
10. D8 comment/docstring corrections (+ settings.py:338-340).
11. Full gate (`ruff check webapp/ src/` + pytest, tail-read NOT exit-code) baseline-identical → **e2e per §6** (step 0 env reconcile FIRST).

## 4. Decisions (supersede v1/v2)

- Q1 field-map/utility-small split — kept (incompatible latency contracts).
- Q2 tokens in the universal row — kept, messages-summed (round-2 M1).
- Q3 canary skip on provider — kept, now with plumbing (D7).
- Q4 env kill-switch — kept, arming-restart disclosed.
- Q5 report in admin — kept.
- New: retry-ladder delivery to all stems = next wave (behavior-preserving this wave); tokens from messages not client; identity via result not response_metadata; Test action 1024 tokens.

## 5. Risks / rollbacks

- Instant rollback per row / selection / fleet (admin actions); absolute via `AGENT_MODEL_CONFIG_ENABLED=0` (env change + celery restart).
- Contamination modes visible not silent: `swapped=1`, mixed-job exclusions, ok=0 rows, `LITELLM_FALLBACK_MODEL` warning, `ladder=` field.
- Compose changes ARE in scope (declared): django service gains LITELLM_* (+ optional LITELLM_FALLBACK_MODEL / AGENT_MODEL_CONFIG_ENABLED); `.env` gains BASE_URL+key swap. Model FLIPS stay restart-free; env-var changes are not.
- Reasoning models: benign through the client stack (verified vs 1.6.2); cost = latency + tokens_out inflation (measured, disclosed); no max_tokens is set on react agents (no drown risk in live jobs).
- No new Python dependencies; deploy order standing rule: django+celery BEFORE browser-service.

## 6. E2E checklist (builder executes literally; ~3 h wall)

**Step 0 — Env reconcile (one-time, ~10 min, BEFORE anything litellm).** `.env`: set `LITELLM_BASE_URL=https://litellm-production-faa2.up.railway.app/v1` (note `/v1`), replace `LITELLM_API_KEY` with the litellm.env key via redirection — NEVER printed (`grep '^key=' litellm.env | cut -d= -f2- > tmp` style). docker-compose.yml django service: add `LITELLM_BASE_URL`/`LITELLM_API_KEY`/`LITELLM_ENABLED` (same ${VAR:-} pattern). `docker compose up -d django celery-worker` (recreate; browser-service untouched). Canary: one streaming call with `stream_options={"include_usage":true}` through BOTH the litellm route and Z.AI direct — both must accept (400 here = stop, every streaming call dies). PASS: `docker compose exec celery-worker printenv LITELLM_BASE_URL` shows /v1 URL; GET `$LITELLM_BASE_URL/models` (Bearer from env) lists both openrouter models.
**Step 1 — Gate green.** Full gate baseline-identical (read output text; pipe-to-tail masks exit codes).
**Step 2 — Admin smoke.** Row: agent=`nav-skill-review`, model=`litellm/openrouter/z-ai/glm-5.3-flash`, enabled=True → Test action. PASS: streaming returns, tool_calls non-empty, finish_reason=="tool_calls", TTFB + reasoning split displayed, "effective now" shows the model + source=admin.
**Step 3 — Playground pre-job smoke (~15 min).** site_analyzer via Agent Playground (seed per testing_guide §5; playground runs in celery-worker = real env parity). PASS: log `Creating agent 'site_analyzer' (model=litellm/...)`; run completes. Don't overlap with a live job (worker is shared).
**Step 4 — Main e2e job (~45-60 min).** ONE job via the w67 CSRF pattern: **never-scraped** royaldesign.com/us listing URL (sibling category of mixing-bowls — skip flags are URL-keyed; tail agents early-return on rescraped URLs), `nav_method=listing`, `scope=firstn`, `scope_value=10`, `content_type=product`, core 4 fields, `force=1`. Watch `docker compose logs -f celery-worker | grep -E "Creating agent|\[MODEL|dead_invocation|breaker|PermissionDenied|navigate_skill_review"`. PASS: job SUCCESS with nav-skill-review RAN (not skipped); SQL `SELECT created_at, agent, content FROM scraper_sessionlog WHERE job_id=<J> AND content LIKE '[MODEL]%'` shows `requested=litellm/openrouter/z-ai/glm-5.3-flash source=admin effective=<same> ok=1 swapped=0 tokens_in>0 tokens_out>0`; `nav_learning_report.json` in scrapers/<slug>/analysis/; report page (D6.5) shows the group NOT excluded/mixed. Proxy discriminator: `effective` echo carries the `openrouter/` prefix through the proxy (Z.AI direct echoes bare `glm-5.3-flash`).
**Step 5 — Revert-to-env live (~30 min).** Admin action "Revert selected to env" → SECOND small job (another fresh URL, firstn 5). PASS: nav-skill-review row `requested=glm-5.3-flash source=env`, swapped=0.
**Step 6 — Dead-model drill (~15 min, no job burn).** Row model=`litellm/openrouter/deepseek/deepseek-v4.1-flashtypo` enabled=True → playground re-run. EXPECTED (corrected): immediate `PermissionDeniedError` 403 `key_model_access_denied`, ZERO retries, NO breaker events, task FAILED loud. Then optional THIRD job: EXPECTED job still SUCCESS; nav-skill-review dead path writes ok=0 row `requested=<typo> effective=<typo> swapped=0` + `dead_invocation` ToolCallLog row; all other agents env and unaffected. **There is deliberately NO swap — 403 is the caller-bug class.**
**Step 7 — Optional breaker-swap arm (~20 min, only BEFORE step 0's env switch, or with a deliberately 402-dead row).** `litellm/standardcompute` (health-class 402 → breaker-recorded) → after 4 failures next client builds on `ZAI_MAIN_MODEL`. PASS: [MODEL] rows `requested=litellm/standardcompute effective=glm-5.3-flash swapped=1`. Only controlled swapped=1 demo available.
**Step 8 — Cleanup.** Revert row to env (or leave a deliberate A/B row with user sign-off); archive logs; export report data if the A/B window matters (failed-group SessionLog purges at 7d).

Estimated spend: cents-scale (probe per-call costs ~2-9e-05; a 10-item job on a flash model trivial).
