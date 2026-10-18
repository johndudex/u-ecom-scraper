# Wave-68 Bonus Bugfixes: RCA + Fix Plan (2 bug classes, 3 instances)

**Status:** RCA complete (2 parallel read-only deep-dives, 2026-10-18). Awaiting user review. Nothing built.
**Relationship to wave-68:** these fixes are independent of the model-config build (wave-68 plan D9/D10 = abbreviated previews of Parts A/B below; the RCAs amend both). They can ship first or ride with wave-68 — user's call. All work targets the current branch `wave-42e-antibot-section`.

---

## Executive summary

- **Bug 1 (micro-lane heartbeat): CONFIRMED but MOOT today** — doubly closed (no setter code exists AND LocMem makes writes invisible). Fail-safe for routing, fail-**unsafe** for the rescue arm under partial activation. **The RCA found a THIRD instance of the same class that IS live in prod** (tester-skips /health gauge stuck at 0 since wave-33).
- **Bug 2 (playground KeyError): CONFIRMED and worse than flagged** — `browser_traverse` is the **default-selected dropdown option** (Run with defaults = guaranteed KeyError), docs/testing_guide.md §5 actively instructs users into the other dead choice, and `scraper_analyzer` is a true **regression** (worked Jun 26 → Jul 22, broken since commit `a66e33f`), live in prod since July.
- Both bugs shipped past a 5,430-test green gate for the same two reasons: tests mocked the failing accessor instead of exercising the real backend, and no invariant test pinned "choices ↔ dispatch map" consistency. Part C adds systemic nets for both.

---

## Part A — micro-lane heartbeat: `django.core.cache` across processes

### RCA verdict: CONFIRMED (with precision upgrades)

`webapp/scraper/micro_lane.py:37-39` reads `MICRO_HEARTBEAT_KEY` (`:27`) through `django.core.cache`; `webapp/config/settings.py` has **no `CACHES` setting** → per-process LocMemCache. Readers span **three containers**: django (`views.py:356, :844`), celery-worker prefork children (7 resume/redrive/redispatch call sites, `tasks.py:1465`–`:6035`), and the **celery-events container** (rescue arm `tasks.py:5508`, guard `:5520`, beat-routed via `settings.py:274`). A Stage-3 micro worker would be a fourth.

1. **Moot today:** no heartbeat setter exists (`git log --all -S MICRO_HEARTBEAT_KEY` → only `ff03b3a`, the reader + docstring; docstring `micro_lane.py:16-18` says Stage-3 owns the setter). No `micro`-queue service in compose; none running. The lane is closed twice over.
2. **Failure direction:** routing fails SAFE — `route_queue_for_job` (`micro_lane.py:44-56`) returns `""` (main queue, byte-identical to pre-wave-67) on every miss. But the rescue arm fails UNSAFE under partial activation: if dispatch ever runs in the prefork child holding a fresh heartbeat while other processes read it dead, live micro rows get re-published to main under fresh ids (inert only via the wave-15 entry claim; worst case = duplicated work, not corruption).
3. **Test gap:** `tests/test_wave67_q3_micro_lane.py` never executes a real `cache.set`/`cache.get` — `TestHeartbeat` monkeypatches `cache.get` with lambdas; everything else stubs `_micro_worker_alive` itself.
4. **Dead code:** `MICRO_HEARTBEAT_FRESH_S` (`micro_lane.py:28`) is declared, never used — the <90s freshness contract is enforced by nothing.
5. **Class history:** third instance. Jobs 351/352 (`graph.py:4688-4697`) and 582/583/584 (`tasks.py:1183-1190`) are documented in code comments — this one was written after both lessons.

Full `django.core.cache` audit (RCA-verified):

| Site | Purpose | Verdict |
|---|---|---|
| `micro_lane.py:37-39` | heartbeat | **BROKEN** (moot; fix in scope) |
| `browser_http.py:528` write / `:538`+`views.py:2691-2749` read | tester-skip counter → /health gauge | **BROKEN + LIVE IN PROD** (wave-33, on main) — gauge has read 0 forever; comment `browser_http.py:521-524` claims "Redis in prod", false |
| `views.py:2879-2882` | health-alert dedup | SAFE locally; semi-degraded on prod multi-worker gunicorn (duplicate alerts possible). Benign — leave, no scope |
| `tasks.py:4702/:4730` | watchdog sightings | degraded-but-SAFE by documented design (`tasks.py:4695-4696`, `_provably_absent` silence rule) — leave |

### Fix plan (TDD)

- **A1 — neutral store:** move `_RedisSetnxStore` (`tasks.py:1252-1283`) to new `webapp/scraper/redis_store.py` (function-level imports dodge the `tasks.py:35` → `micro_lane` circular); re-export from tasks for compat. **Add plain `set(key, value, ex=timeout)`** — heartbeat is last-writer-wins; the existing `add()` is NX-only and would break refresh. `REDIS_URL` (`settings.py:118`) + `redis>=5.2` already present.
- **A2 — reader rewiring:** `_micro_worker_alive` reads via the Redis store; **wire `MICRO_HEARTBEAT_FRESH_S` into the reader** (stored timestamp/TTL check ≤ 90s) so freshness is code, not convention. Keep `except Exception: return False` (degrade-to-dead).
- **A3 — setter contract:** module docstring specifies the Stage-3 setter MUST use the same store with `ex=FRESH_S` (Stage-3 stays user-gated; we ship the correct hook, not the worker).
- **A4 — live prod fix (same pattern, same PR):** tester-skip counter (`browser_http.py:521-540`) → Redis store; correct the false comment. Repairs the /health gauge and makes the counter real for the first time since wave-33.
- **Tests:** store round-trip through a real redis client (two client instances, write→read→TTL→overwrite); **source-contract test** asserting `_micro_worker_alive` and the gauge path import no `django.core.cache` (precedent: `test_wave24_writer_prompt.py`); A2 behavior tests re-pinned to the store.
- **Explicitly rejected:** global `CACHES` + django-redis — new dependency, and a LocMem→Redis swap silently changes 4 unrelated behaviors (counter becomes real, sightings shared, dedup global) plus a network hop on hot paths. Revisit deliberately someday, motivated by A4 — not as a side effect.
- **Honest limits:** no live e2e possible (no micro worker; Stage-3 user-gated) — behavioral + source-contract tests are the evidence, same standard as wave-60/61 divert arms.

---

## Part B — playground dead choices: `browser_traverse` + `scraper_analyzer`

### RCA verdict: CONFIRMED (one correction, one escalation)

Crash path verified: `AGENT_CHOICES` (`models.py:759-768`) offers both → `tasks.py:6308` `_build_agent(pg.agent_name, ...)` → `subagents.py:1362` bare `AGENT_PROMPT_MAP[agent_name]` → **KeyError before any LLM call** (instant, free failure).

**Correction to the critic's framing:** the job does NOT hang — `tasks.py:6337-6343` catches, sets `STATUS_FAILED`, stores `str(exc)[-4000:]`; the template renders it in a red error box. So not a hang: a **guaranteed cryptic failure** (user sees `'browser_traverse'` and nothing else).

**Archaeology:**
- `scraper_analyzer` — **REGRESSION.** Playground born `794e8ed` (Jun 26) with a working dispatch (`AGENT_PROMPT_MAP["scraper_analyzer"]`, temperature, `create_scraper_analyzer`). **`a66e33f` (Jul 22)** removed all three while keeping the `AGENT_CHOICES` entry, when the graph node went deterministic (`_decide_strategy`, `graph.py:5800+`). Worked 26 days; dead since — **live in prod since July**.
- `browser_traverse` — **NEVER-WORKED.** Never a key in `AGENT_PROMPT_MAP` in any commit; no factory ever existed. The choice was added *by the same `a66e33f`* — dead on arrival. The real browser traversal lives at `experimental/nav_traversal/traversal.py` via `_invoke_navigation_traverse` (`graph.py:4887+`), a different invocation path entirely.

**Escalation — the UI routes users into the crash:** `agent_playground.html:24` has `browser_traverse` as the **default-selected `<option>`** (open page → Run = KeyError); `views.py:2386-2392` pre-fills friendly prompts for both; the search-criteria field shows only when `agent === 'browser_traverse'` (template:131); and **docs/testing_guide.md §5 (lines 158-190) instructs "Agent: `scraper_analyzer`"** as step 5 of the 7-step sequence — plus that section is stale ("Deterministic? No"). CLAUDE.md was aligned; the guide and code never were.

**Audit of all 8 choices:** exactly 2 broken (the rest resolve: site_analyzer, nav_skill_review, product_analyzer, code_writer, code_tester, cleanup — two of those via a thinner raw-HumanMessage fallback, working as designed). Ghost config confirms intent: `AGENT_MAX_ITERATIONS_LOOKUP["browser_traverse"]=50`, `["scraper_analyzer"]=25` (`tasks.py:6355,6357`).

**Test gap:** zero playground coverage — no test fires any choice; no invariant pins choices ↔ dispatch map.

### Fix plan (TDD) — option (a): validate + fail-friendly + UI truth. Restore option REJECTED for both.

Restore rejected because: `scraper_analyzer`'s deterministic function needs probe-result + graph-state artifacts the playground's minimal state doesn't have (medium effort, near-zero value — it runs on every real job); `browser_traverse` needs the shared MCP Chrome under `_mcp_browser_lock` — a playground wiring risks colliding with concurrent production jobs on the one shared browser.

- **B1 — submission guard** (`views.py:2413-2438` POST handler, currently only checks non-empty): explicit **playable allowlist = `AGENT_PROMPT_MAP.keys() ∩ AGENT_CHOICES` (computed, not hardcoded)** → 400 with a friendly message naming the playable choices. Note: Django `choices=` cannot do this — `objects.create()` skips `full_clean`, and both names ARE in `AGENT_CHOICES` anyway.
- **B2 — task-level safety net** (`run_agent_task` before dispatch): same allowlist → mark FAILED with the friendly message (defense in depth for rows created via API paths).
- **B3 — UI truth:** remove both options (or disable with "(pipeline-only)" labels) from `agent_playground.html`; **flip the default to `site_analyzer`**; drop the two `_DEFAULT_PROMPTS` ghosts + two `AGENT_MAX_ITERATIONS_LOOKUP` ghosts; rebind/remove the browser_traverse-conditional search-criteria block.
- **B4 — docs:** rewrite testing_guide.md §5 — `scraper_analyzer` is deterministic and not playground-playable; align with CLAUDE.md.
- **B5 — the systemic net:** one-line cross-map invariant test — **every `AGENT_CHOICES` entry must resolve in `AGENT_PROMPT_MAP`** (would have caught the regression the day `a66e33f` landed) + guard tests for B1/B2 + default-option test.
- **No migration** (leave `AGENT_CHOICES` itself intact — the allowlist does the work; pruning choices would touch a persisted CharField's metadata for no gain).

---

## Part C — systemic rule (why this class keeps shipping)

Both bugs passed the full gate because tests mocked the failing seam instead of exercising it, and no invariant test pinned cross-map/cross-process consistency. Standing rule adopted in this wave's tests, and worth applying on future waves: **any test of a cross-process signal or a dispatch-table mapping exercises the real backend (round-trip) or pins the invariant (source-contract/cross-map) — never mocks the accessor under test.**

## Build order (TDD, red-first)

1. A1 `redis_store.py` extraction + `set(key, value, ex)` (+ round-trip tests)
2. A2/A3 micro-lane reader + `FRESH_S` wiring (+ source-contract test)
3. A4 tester-skip gauge → store + comment fix (+ tests)
4. B1/B2 allowlist guards (+ tests)
5. B3 template + ghosts (+ default-option test)
6. B4 docs; B5 cross-map invariant test
7. Full gate (`ruff check webapp/ src/` + pytest) baseline-identical; lightweight e2e: POST playground with `browser_traverse` → expect 400 friendly; `/health` gauge path smoke.

## Risks / rollbacks

- All fixes are additive guardrails or rewires with instant revert; no migrations, no compose changes, no deploy-order constraint for local work (standing django+celery-before-browser-service rule applies only when this reaches Railway via the usual EB flow).
- Behavior change to be aware of: A4 makes the tester-skips counter **actually count** — the /health gauge will move off 0 for the first time since wave-33 (that's the fix working, not a regression).
