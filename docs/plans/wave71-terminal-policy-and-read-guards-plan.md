# wave-71 — Terminal-Policy Execution Gates + First-Draft Read Guards + Cached-Rung Ladder Restart

Status: PLAN — CRITIQUED (adversarial fork verdict SOUND-WITH-FIXES 2026-11-10;
all findings applied — see Critique trail at bottom). TDD next.
Objective: stop three traced production loss classes where **real yield on the table dies at a mechanically-blind gate or rescue**, plus the first-draft writer read-death class and the cached-rung ladder-skip class:

| Fix | Traced prod instances | Loss shape |
|---|---|---|
| W1(i) | 1637 truesociety (185 writer calls, ~9.6M input tok, 0 rows executed) | analyzer-documented-unavailable core field chased through the whole fix ladder, then cleanup with 0 rows |
| W1(ii) | 714 briscoes search (3 clean PASSes 0.93/0.95/0.95, zero execution) | query-narrowed run judged against an all-time-best full-catalog prior |
| W1(iii) | 1637 seq 205 (+ env class) | browser **launch** failure classified as a code bug; budget consumed on a non-code defect |
| W1(iv) | 712 briscoes navigation (cycle-4 PASS 0.90 ready=true → cleanup retry=3/2) | certified PASS at exhausted budget dies in the cleanup arm |
| W2 | 1594 / 1587 / 1580 (identical signature) | first-draft writer re-reads templates/*.py 20+ times, never writes, INVOKE-TIMEOUT 2585s, zombie latch, same-template rerun |
| W3 | 1630 scentbird (+ Nov-9 prod residential-tier deaths) | cached browser rung fails during a browser-service storm → skipped cheap rungs never tried → all-fail → FAILED |

Killed candidate NOT revived: ~~C4 strategy-switch dedupe~~ (wave-67 S1 already never commits a reverify-blocked pick, graph.py:6596-6623; revival condition on ledger Row 68).

HEAD 5d7e39d, branch wave-42e-antibot-section. All anchors below re-verified against the working tree on 2026-11-10; drift vs the synthesis is flagged inline.

---

## Evidence base (file:line anchors — re-verified; path-corrected per critique of the pack)

### W1 — `webapp/agents/nodes/route_after_testing.py` (3311 lines)

- **Null-core gate**: `_core_field_zero_coverage` def `:1144-1228`; artifact branch via `_artifact_core_coverage` `:1111-1142` which returns `(rows_readable, dead_field)` — **the FIRST dead core column in declared order only** (via `null_core_columns(...) → dead[0]`); claims-based fallback `:1193-1228` requires `successful_extractions > 0`. Forced severity escalation at `:2361-2370` (`missing_core and not high_severity → high_severity = True`). Synthesis anchor :2363-2370 correct for the call site; the def is at :1144, not :2363.
- **PASS arm** `:2543-2592`: conditions at `:2543-2552` — `assessment=="PASS" and confidence>=MIN_CONFIDENCE_PASS(0.85) and _extracted_item_count(report)>0 and not high_severity and not _contract_bad and not _count_regression and not _volume_reason and not _det_blockers`. **No retry_count check** — a clean PASS returns `field_confirmation` regardless of budget. Phase-coverage downgrade `:2562-2577`; `_cov_reason` fall-through `:2578-2589`; clean return `:2592`.
- **Ground-truth override** veto list `:2650-2658` (`not _cov_reason and not missing_core and not _contract_bad and not _count_regression and not _volume_reason and not _det_blockers and _scraper_has_real_items(...)`), return `field_confirmation` `:2686`.
- **Confident-fail veto** `:2642-2647` — FAIL + `ready_for_execution is False` + budget remaining vetoes the override. **NOT touched in v1** (see D1 scope note).
- **The SIX null-core veto sites** (wave-55 GAP-1a ship-guards, jobs 1219/1227) — the synthesis listed four; the complete set is:
  1. `:2226-2239` — no-report FINAL rescue veto (`_nr_missing_core`, computed `:2196`);
  2. `:2263-2276` — no-report exhausted rescue veto;
  3. `:2717-2730` — access-wall ×2 rescue veto (`cascade-access-wall-null-core`);
  4. `:3033-3048` — exhausted partial-output arm veto (`cascade-exhausted-partial-null-core`);
  5. `:3073-3084` — exhausted intake (skip_approvals) rescue veto (`cascade-exhausted-rescue-null-core`);
  6. `:3283-3294` — exhausted catch-all partial gate (`not missing_core and confidence >= MIN_CONFIDENCE_PARTIAL and _scraper_produced_valid_output(state)`).
- **Count-regression gate** `:2408-2453`: `_narrowed` `:2424-2428` exempts scope ∈ {firstn, filter}, non-empty `scope_value`, input_mode ∈ {url_list, list_page} — **NOT search_term**; the prior is the ALL-TIME-BEST completed run (`order_by("-product_count")` `:2432-2441`, threshold `prior >= 20`, trip at `tested_n > 5 and tested_n < prior*0.10` `:2442-2453`). `input_mode` vocabulary verified: {navigation, list_page, search_term, url_list} (state.py:65; graph.py:2434/7168/11215); **no query-text state key exists** — a search_term's query lives in input_urls.json, not state.
- **Classifier** `classify_test_failure` def `:246-461` — signature `(report, strategy, state=None)`; crash read `:271-278` (top-level + `script_checks.crash_error` fallback); booleans `:280-287` — `is_traceback = bool(_TRACEBACK_RE.search(crash)) and not is_timeout` at `:284`. `_TRACEBACK_RE` def is at **`:28-33`** (synthesis said :34-39 — drifted 6 lines). Arm order: selector-crash `:298`, absent-draft `:304`, rate-limited `:311`, throttled `:321`, navigate-unavailable `:336`, … traceback `:414-416`.
- **Budget-free retest consumer** `:3136-3162`: `_action == "retest"` → backoff `min(30*(n+1), 60)`s → `code_tester`, `test_retry_count` deliberately untouched, cap 2 then converts to `"scraper"` (`:3157-3162`). Pinned by tests/test_wave22_forced_retest.py and tests/test_w8_throttle_tolerance.py (the latter pins arm order, e.g. `test_selector_crash_still_wins` :133).
- **Two-arg caller** (state-independent requirement): graph.py:6125 `classify_test_failure(_prior_report, _prior_strategy)`.
- **Retry bump**: `_invoke_code_writer` bumps `test_retry_count` unconditionally on re-entry with a truthy test_report — graph.py **`:9164-9175`** (verified). W1(iii) protects this upstream (the writer is never entered on a retest route); no graph change.
- **Exhausted gate** `:3029-3134` (skip_approvals cleanup `:3097-3122` — the `[W26-8]` "silent cleanup arm" comment at `:3102-3104` is the briscoes residue arm); classify arms follow at `:3164-3311` (strategy `:3189-3205`, scraper `:3206-3214`, remap-denial `:3228-3243`, remap `:3244-3262`, refine-fix fall-through `:3263-3278`).
- **Grace**: `_terminal_after_grace_check` `:2023-2059` — fires on dest ∈ {cleanup, human_approval}, not FINAL sentinel, `remediation_grace_used < 1`, structural fingerprint present and unseen (cap 1). `_remediation_fingerprint` reads the report's remediation struct.
- **Rescue predicate**: `_scraper_has_real_items` def `:763` — tiers: `report.sample_products` `:777` → `report.sample_output` `:787-792` → newest output JSON on disk with freshness floor `:841-925`. **`report.sample_products` is structurally near-dead: the code-tester output schema (.opencode/agents/code-tester.md:118-165) has NO `sample_products` key** — the tester's structured yield lives in `results.successful_extractions` + `results.field_coverage` only.
- **Env-switch precedent in this file**: `_fast_fail_escalation_enabled()` `:2112-2122` (`SCRAPER_FAST_FAIL`, default off).
- **Cascade logging**: `_log_cascade(state, action, reason)` — one `[CASCADE]` SessionLog row per decision; every arm logs.

### W2 — `webapp/agents/tools/filesystem_tools.py` + `webapp/agents/subagents.py`

- `read_file` dispatch **`:794-915`**: `_enforce_root` `:817`, file read `:820-830`, `MAX_READ_CHARS=50_000` `:832`, line-window arm `:836-871`, offset arm `:873-882`, **untargeted whole-file head+tail+SNIPPED `:894-914`** (`_LARGE_READ_HEAD/_TAIL = 20_000` `:47-48`) — ~40K context per read of a 63.5K/103.5K template.
- The embed note that DIRECTS span reads: `_do_not_read_note` draft_context.py **`:63-80`** (file-kind branch `:72-79` — "read the SPANS you need … do NOT read the whole file back into context").
- Wave-68 breaker family: state dict `_WRITER_LOOP_BREAKERS` `:159-173`; classes tuple `WRITER_LOOP_BREAKER_CLASSES` `:199-204`; per-cap env readers `:215-244` (marker trap 6 / no-progress 40/80 / fixation 10 / pre-write 40-80 — calibrated for ~2.5s turns, never fires in the 90-120s/turn first-draft regime before the graph.py:3072 `WRITER_MAX_TIMEOUT=2700` wall); `reset_writer_loop_breakers` `:247-259`; readback `writer_loop_breaker_state()` `:262-264`; `check_writer_loop_breakers` `:267-303` (raise-in-node contract); read-only counter + one-time nudge `_note_readonly_progress` `:381-430`; post-write reset `_reset_progress_streaks` `:366-378`.
- Wiring: pre-model hook subagents.py `:1767-1769` (raise unwinds the window; a tool raise would only be fed back); `[LOOP-BREAKER]` emitter graph.py `:9666-9670` keys on `WRITER_LOOP_BREAKER_CLASSES` (imported graph.py:121) — **a new class in the tuple auto-wires telemetry and the hook**. Breaker classes are deliberately NOT window-death strikes (no other graph.py references).
- **Arming seam**: `create_code_writer` subagents.py **`:903-938`** (def `:903-909`; already calls `reset_syntax_reject_streak()` + `reset_writer_loop_breakers()` at window start, one seam covering all three invocation sites). embed_kind selection: graph.py `:9493` — `embed_kind="draft" if _eow_active else "file"`; finisher `:8844-8847` and escalation `:8977-8980` always pass `"draft"`. **`embed_kind == "file"` ⟺ first-draft window** (no parseable matching prior draft). filesystem_tools today receives NO embed_kind — the gate flag must ride the breaker dict (wave-68 latch pattern).
- Prompt pins that constrain W2 text placement: tests/test_wave25e_embed_redesign.py `:412-445` (`_contract_fix_message` must not promise "full template is in your system prompt" nor reference `templates/`; code-writer.md must not order `read_file` of the template) — these pin **graph builders and prompts**, not tool replies. Wave-59 diet pins: tests/test_wave59_embed_file_diet.py (`:71-97` — the bounded file embed must point at the real templates/ path with map line spans).

### W3 — `webapp/agents/tools/probe_tools.py` (1486 lines)

- Ladder order `ESCALATION_STEPS` `:44-60` — 9 HTTP-flavoured rungs (direct_http → … → fingerprint_safari184_residential) then 6 browser rungs (playwright_none → cloak_residential): **strictly cheap→expensive**.
- Cache read `_get_cached_method` `:119-157` (TTL `CACHE_EXPIRY_HOURS`; captcha rows ignored `:130-135`; empty-method rows ignored `:136-142`).
- **Skip-start**: `:418-425` — cached non-captcha method → `skip_to` = its ladder index; **`:717-719` `if i < skip_to: continue`** — the skipped prefix is never measured. On cached-rung failure the loop continues at `skip_to+1…end`; the cheaper prefix is lost.
- Bound consumers that must stay intact: not-found terminal `:772-807` (wave-21 T5, no cache write), throttle park `:809-848` (wave-33 C1a, no cache write), negative-tail cache refresh `:850-886` (wave-32 B2 field-scoped writes), honest all-fail tail `:888-931` (wave-55 H1 census).
- Success path `_handle_success` `:469-481` (+ `_save_probe_cache`); `attempts`/`max_steps` cap `:725-734` (intake latency bound — inside the loop body, so it caps any pass).
- Do-not-touch: `_probe_cache_note` graph.py `:11128-11193` (telemetry, honesty-pinned); ProbeCache row semantics (tests/test_wave32_probe_cache_truth.py, tests/test_wave55_probe_honest_tail.py:438-470).
- Deferred vector (not adopted by consensus): agent-tool single-rung cache hit `:1191-1208` — see Scope honesty.

### `_INFRA_MARKERS` gap (W1(iii) evidence)

- `webapp/agents/tools/browser_http.py:344-349`: `_INFRA_MARKERS = ("BROWSER_SERVICE_UNAVAILABLE", "navigate_throttled", "memory gate tripped", "Errno 11")` — **no launch-failure signature**. Consequence chain verified: `report_is_infra_blocked` (`browser_http.py:394-424`) does not excuse a "Failed to launch" report (not in the marker sets) → no park → the cascade classifies it → `_TRACEBACK_RE` matches the `…Error:` in Playwright launch text → `("scraper", …)` → budget-consuming code-fix → the `:9164-9175` bump. This is 1637 seq 205 exactly ("environment, not code" in the router's own text, budget consumed anyway).

### Evidence contract for W1(i) — CORRECTED per adversarial critique + prod pull

- `.opencode/agents/product-analyzer.md:120-137` (read verbatim): the **PROVEN**
  NOT-available marker is an entry whose **`notes` name ≥3 probed samples**
  ("checked codes 62311, 60142, 58890 — absent in all 3"). **`tested: false` +
  notes is explicitly the UNPROVEN marker** ("If you cannot get 3 samples …
  do NOT write 'not available'"). The original plan keyed D1 to `tested is
  False` — exactly backwards. D1's gate is redesigned below (anchor-free +
  notes + no live-render verdict; `tested is False` does NOT fire).
- Prod-grounded facts (job 1637 log pull, 2026-11-10):
  - The launch-failure crash text is **`pthread_create: Resource temporarily
    unavailable (11)`** (seq 195/197/201 — tester: "OS-level thread exhaustion
    in the browser_service container… a transient environment failure, not a
    code defect"). None of the original D3 regex alternatives match it, and
    `_INFRA_MARKERS`' existing `"Errno 11"` does NOT match the `(11)` form.
  - The router's own code-fix reason at seq 205 already showed launch awareness
    — "exited 1 at browser LAUNCH (environment, not…)" — yet charged the
    budget: the awareness exists, the ROUTING doesn't.
  - `not_available_fields` (the vocabulary the prod tester cites three times)
    appears NOWHERE in the repo — it is writer/tester-improvised. The durable
    contract is the product-analyzer.md evidence rule above; the TDD fixture
    encodes that shape, not the improvised key.
- Field-entry shape in state: `state["content_analysis" | "product_analysis"]["fields"][<name>] = {tested, notes, example, verified, resolved_value, render_provenance, …}` — readers verified at subagents.py:570-600 (`info.get("notes")`, string-vs-boolean `tested` vocabulary) and src/field_verification.py:272/340-360.
- **Critical vocabulary fact**: `info["tested"]` carries EITHER the analyzer's boolean OR field_verification's string verdict (`"verified"/"empty"/"skipped"`, which **overwrites** the boolean when a live-render check ran, field_verification.py:350). String-verdict ⇒ live-render evidence exists ⇒ never exempt. `_remap_proven_dead` (`:72-97`) is the sibling precedent reading the same entries dict with the string vocabulary.
- Anchor-read precedent: route_after_testing.py:1548-1552 already reads the
  extraction-anchor keys (selector/api_path/jsonld_key/attribute) — D1 reuses
  that idiom. A field WITH an anchor is a MAPPED field and can never be
  "unavailable" (wave-55 1219/1227 protection).

---

## Design

### D1 — W1(i): documented-unavailable exemption (evidence-gated, extends `_remap_proven_dead`'s machinery)

**New helper** in route_after_testing.py, placed directly after `_remap_proven_dead` (`:97`) so the two evidence readers of `analysis["fields"]` sit together:

```python
def _field_documented_unavailable(state: ScrapeState, field: str) -> bool:
    """[wave-71 W1i] True when the product-analyzer DOCUMENTED <field> as not
    published by this site under its evidence contract
    (.opencode/agents/product-analyzer.md:120-137: >=3 probed samples named in
    notes, or tested:false + an explicit note). Fires ONLY on the analyzer's
    boolean vocabulary: field_verification overwrites `tested` with a string
    verdict ("verified"/"empty"/"skipped") whenever a live-render check ran,
    so any live-render evidence present in state defeats this exemption and
    the proven-dead lane (wave-32 C2) keeps its own contract."""
```

Gate (ALL required, else False — fail closed; CORRECTED per critique):
1. `_field_unavail_exempt_enabled()` — env `SCRAPER_FIELD_UNAVAIL_EXEMPT`, read at call time, same string-set idiom as `_fast_fail_escalation_enabled()` (`:2112-2122`); anything but {1,true,yes,on} → False → **byte-identical router** (default-OFF allow-set).
2. `analysis["fields"]` entry exists for `field` (lookup `entries.get(field) or entries.get(str(field).strip().lower())`).
3. **No extraction anchor**: the anchor-read idiom of :1548-1552 — selector, api_path, jsonld_key, attribute all falsy. A MAPPED field is never "unavailable" (this is the wave-55 1219/1227 ship-guard expressed positively).
4. No `resolved_value`.
5. `str(info.get("notes") or "").strip()` non-empty — the contract's marker that the analyzer explained the absence (the PROVEN contract wants ≥3 probed samples named in notes; deliberately NOT regex-parsed — a "≥3 identifiers" parser would silently fail on legitimate phrasings and turn the fix off exactly when 1637 needs it; unsupported claims are bounded by R2 + the kill switch).
6. `info.get("tested")` is NOT a live-render string verdict (`"verified"/"empty"/"skipped"` — live-render evidence exists ⇒ not exempt) AND is NOT boolean `False` (the UNPROVEN marker, product-analyzer.md "could not get 3 samples" ⇒ not exempt). Accepted literals: absent, `True`, or the malformed string `"false"` (cannot collide with the verdict vocabulary, field_verification.py:350 — pinned in the truth table).
7. `field` is in the core judged set (caller-guaranteed — only invoked on values returned by `_core_field_zero_coverage` / `_nr_missing_core`).

**Effective-gate plumbing** (no new state fields; routing functions cannot mutate state, so this is computed per call):
- `:2363`: keep `missing_core = _core_field_zero_coverage(report, state)`; add
  `missing_core_gate = None if (missing_core and _all_dead_columns_exempt(state)) else missing_core`,
  where `_all_dead_columns_exempt` recomputes the dead-column list
  (`null_core_columns(...)`) and requires **EVERY** dead column to pass
  `_field_documented_unavailable` — not just the first (this is the R1 kill:
  price-before-title user field order can no longer mask a real title mapping
  bug, because a non-exempt dead column keeps the gate closed). If the dead
  list cannot be recomputed (claims-based fallback path has no column list),
  **fail closed**: gate = raw `missing_core`.
- `:2196`: same for `_nr_missing_core` → `_nr_missing_core_gate`.
- Replace the **veto-driving** reads with the gate values at the veto sites
  — CORRECTED site list per critique: `:2226`, `:2263`, the access-wall
  rescue pair **`:2709` + `:2717` (swapped TOGETHER — :2709 is the rescue's
  positive gate; swapping :2717 alone would remove the
  `cascade-access-wall-null-core` log row while the route stays terminal, a
  silent arm)**, `:2865` (FINAL-attempt rescue), `:3033`, `:3073`, and the
  override list `:2650-2658`. `:3283` is **dead code** (the exhausted block
  :3031-3134 and the :3216 block each return on every path; no test
  references the arm) — annotate dead in a comment, do not swap. The
  redirect kwargs at `:2828`, `:2891`, `:3116` keep citing the RAW
  `missing_core` so cleanup reasons stay truthful. Keep the raw value for
  all log text.
- Severity escalation `:2364-2370`: `if missing_core_gate and not high_severity:` — when exempt, the tester's own severity stands.
- Every exemption firing logs a distinct honest row: `_log_cascade(state, "field-unavail-exempt", f"core '{field}' documented unavailable by product-analyzer evidence contract → gate cleared")` (wave-49/55 logging convention: no silent arms).

**What this buys per verdict shape**:
- PASS + rows-with-null-column (1637 seq 348): escalation skipped → PASS arm conditions now hold → `field_confirmation` **immediately** (no refine-fix, no cascade) — the existing PASS arm is the route; no new arm. This is the shape that carries the wave (1637 was PASS both times).
- FAIL + rows-with-null-column: the confident-fail veto (`:2642-2647`) still blocks the override while budget remains → ≤2 bounded fix cycles → at exhaustion the effective gate clears the missing_core veto **but the rescue still requires `_scraper_has_real_items`** (title + a populated non-bookkeeping field, src/content_types.py:501/520-538 — CORRECTED per critique; the original FAIL-shape claim omitted this floor). For a title-only catalog whose rows carry title + bookkeeping fields, verify the floor passes with the actual content-type definition during TDD; if the floor fails for title-only rows, the FAIL shape still terminal-cleans (acceptable: D4 covers certified PASSes, which is the traced class). TDD fixture MUST include rows satisfying the floor so the pin exercises the exemption, not a gutted ship-guard.
- The ship-guard survives: every veto site keeps its `_scraper_has_real_items` / `_scraper_produced_valid_output` floor — a run whose rows lack title cannot walk out of any arm with or without the exemption.

**D1-grace — exempt remediations do not re-arm the grace** (`_terminal_after_grace_check` `:2042-2052`, ~10 LOC): after the fingerprint checks, read the report's remediation; if `remediation.get("field")` (or any name in `remediation.get("fields")`) is documented-unavailable, return `dest` unchanged and log `_log_cascade(state, "grace-field-unavail-exempt", …)`. A writer cycle cannot create content the site does not publish — this kills 1637 seq 531's 4th window. The exemption helper is env-gated, so `SCRAPER_FIELD_UNAVAIL_EXEMPT=0` restores the grace byte-identically.

### D2 — W1(ii): count-regression scope fix — **option (a) scoped, not option (b)**

`_narrowed` (`:2424-2428`) gains `search_term`:

```python
_narrowed = (
    _scope_cr in ("firstn", "filter")
    or bool((state.get("scope_value") or "").strip())
    or (state.get("input_mode") or "").strip() in ("url_list", "list_page", "search_term")
)
```

Reasoning (decision #1 in §Open design decisions): a keyword-search run is inherently a bounded subset of the catalogue — 20 rows for a query against a 9,845-item all-time-best prior is not a discovery signal, it is a scope mismatch (714). Option (b) (compare against this run's own discovery evidence) is **more truthful but cannot replace the gate**: comparing extracted-vs-this-run-discovered is blind to the exact failure the gate exists for (discovery itself regressing — job-10's 3,616 → 68), because when discovery regresses, this run's discovered count regresses with it. So (b) can only supplement, and it needs a this-run discovery-count signal the router does not reliably have. `navigation` stays gated (it is the job-10 class); navigation-with-query is already covered by the `scope_value` arm — **no distinct query state key exists today** (verified; the query rides input_urls.json). If intake later adds one, `_narrowed` extends then. Both arms get pin tests (§TDD).

### D3 — W1(iii): launch-failure → budget-free retest (classifier regex arm)

New module regex next to the sibling classifiers (`:28-69`), NOT in browser_http.py — **grounded on the real prod crash text** (1637 seq 195/197/201: `pthread_create: Resource temporarily unavailable (11)`):

```python
# [wave-71 W1iii] Browser LAUNCH/DEATH failures are ENVIRONMENT verdicts: the
# draft never ran (or Chrome died mid-run outside draft control), so they say
# nothing about strategy or code. Grounded on prod 1637 seq 195/197/201:
# "pthread_create: Resource temporarily unavailable (11)" (OS thread
# exhaustion in browser_service) — none of which today's classifier treats as
# env: _TRACEBACK_RE eats the "…Error:"-shaped text and the failure consumes a
# fix cycle (seq 205 — the router's own reason text said "exited 1 at browser
# LAUNCH (environment, not…" and still charged the budget). Also covers
# playwright launch-timeout and Chrome-death texts (scraper_runner.py:297-299/
# 352-368, navigation_scraper.py:862). Launch-anchored so mid-navigation
# "Timeout 30000ms exceeded" (a scraper-logic timeout) NEVER matches.
_LAUNCH_FAILURE_RE = re.compile(
    r"failed to launch"
    r"|pthread_create"
    r"|resource temporarily unavailable"
    r"|target (?:page, context or browser )?(?:crashed|closed)"
    r"|browser (?:has been )?closed"
    r"|executable doesn'?t exist"
    r"|exceeded .*ms.* during .*launch"
    r"|launch .*exceeded.*timeout",
    re.IGNORECASE,
)
```

Arm in `classify_test_failure`, inserted **first** (before the selector-crash arm at `:298`), state-independent (safe for the two-arg caller graph.py:6125):

```python
if _LAUNCH_FAILURE_RE.search(crash):
    return ("retest", f"browser launch/death — environment, not code "
            f"({crash[:80]})")
```

Placement rationale: a launch/death failure is the purest env verdict in the classifier — a log that never ran the draft cannot contain a selector diagnosis. This is a **browser-death class, not launch-only** (critique #12: `target…closed`/`browser has been closed` are mid-run Chrome-death texts) — bounded by the retest cap regardless. The `retest` action reuses the existing budget-free consumer (`:3136-3162`): backoff, `code_tester`, `test_retry_count` untouched, cap 2 then honest conversion to a code-fix (`:3157-3162`). A persistent environment failure therefore degrades to today's path within 2 retests — bounded.

**Negative pin (critique #1)**: plain navigation timeouts — "Timeout 30000ms exceeded" without a launch/launch-anchored token — do NOT match and keep today's classification. The original overlap pin ("Launch exceeded timeout of 30000ms" → retest) is replaced by the grounded pair: `pthread_create…` → retest (the actual 1637 text) and `Timeout …ms exceeded during browserType.launch` → retest (anchored launch form).

**Why not extend `_INFRA_MARKERS`** (necessity critic Row 68 proposed it; rejected): that tuple feeds three consumers (`report_is_infra_blocked` `:394-424` → park route; tester-side issue filtering `:406/:413`). Extending it would route launch failures to `park_browser_unavailable` — a gateway-recovery wait that never ends for a non-gateway launch problem (missing browser binary, thread exhaustion) — and would silently change the tester's infra-issue census. Park is the wrong medicine for a launch failure; a bounded retest with backoff is the right one. Also graph.py `:9164-9175` needs **no change**: the writer is never entered on a retest route.

### D4 — W1(iv): terminal certified-PASS rescue (b-lite), always reachable at exhaustion

New arm immediately **before** the exhausted gate (`:3029-3031`, after the absent-draft `:2972-2998` and park-unhealthy `:3010-3027` arms, after the volume/det bounces `:2752-2786` whose exhausted fall-through reaches it):

Env helper (explicit per critique #8; default-OFF allow-set idiom, sibling of `_field_unavail_exempt_enabled`):

```python
def _terminal_pass_rescue_enabled() -> bool:
    """[wave-71 W1iv] SCRAPER_TERMINAL_PASS_RESCUE env; anything but
    {1,true,yes,on} → False → byte-identical router."""
```

```python
# [wave-71 W1iv] TERMINAL CERTIFIED-PASS RESCUE: when the budget is gone, a
# PASS the tester itself certified (ready_for_execution=true, confidence >=
# the PASS-arm bar) must not die in the cleanup arm — the in-budget PASS arm
# (:2543) would have shipped this verdict; only the budget is different. The
# rescue reads the verdict, not the disk: 712's cycle-4 yield (4 priced rows)
# lived in tester prose and is invisible to _scraper_has_real_items
# (:763-925). Hard vetoes are exactly the mechanical lies a certified PASS
# cannot carry; everything else already had its fix attempts.
# (Exhaustion is the only way this point is reached: the access-wall :2702-2747,
# contract :2811-2843, FINAL :2852-2909, absent-draft :2972-2998 and park
# :3010-3027 arms all return earlier — so no is_final_attempt clause; critique #9.)
if (
    _terminal_pass_rescue_enabled()
    and test_retry_count >= MAX_TEST_RETRIES
    and assessment == "PASS"
    and (report or {}).get("ready_for_execution") is True
    and confidence >= MIN_CONFIDENCE_PASS
    and not _contract_bad
    and not missing_core_gate
    and not _det_blockers
):
    _resc = "field_confirmation" if state.get("skip_approvals", False) else "human_approval"
    logger.warning("route_after_testing: exhausted budget but tester CERTIFIED "
                   "PASS (%.2f, ready=true) → %s (terminal rescue)", confidence, _resc)
    _log_cascade(state, "terminal-pass-rescue",
                 f"exhausted + certified PASS {confidence:.2f}/ready=true → "
                 f"{_resc} (not cleanup)")
    return _terminal_after_retest_check(
        state, _terminal_after_grace_check(state, _resc)
    )
```

- Destination is the **existing rescue arm**: under skip_approvals `field_confirmation` goes straight to `run_execution` (`field_confirmation.py:313` node, auto-approve at `:451-470`, Command routing — no static edge, graph.py:14100-14103) — unattended prod jobs execute, they do not park. Without skip_approvals → `human_approval`. No new interrupt node, no new recording path (wave-49 honest recording rides `field_confirmation`'s existing payload). NOTE (critique #5 correction): `_pass_terminal_update` (field_confirmation.py:26-44) deliberately does NOT latch `clean_pass_seen` at retry ≥ MAX — a D4-rescued job does not latch the wave-67 L2 gate; post-rescue shortfalls recycle the full ladder via `_route_after_execution` (graph.py:6957). Arguably by design; verified, not a break.
- **Hard-veto list is exactly**: `contract_bad`, `missing_core` (post-D1 effective value — the D1 exemption therefore composes), `det_blockers`, plus the arms that already returned earlier (dead-store `:2309-2340`, infra-park `:2146-2173`, fast-fail `:2178-2186`). Deliberately NOT vetoes: `high_severity`-only issues (the tester weighed them and still certified ready — that certification is the point), `_count_regression`, `_volume_reason`, `_cov_reason` (all three have already consumed their fix attempts by exhaustion; blocking on them reproduces the 712/714 zero-execution outcome). The regression-shipping concern is answered in §Residual risks R4 with a measurement bar.
- Confidence bar = `MIN_CONFIDENCE_PASS` (0.85), parity with the in-budget PASS arm — a claim-based rescue at the terminal gate must not accept a lower bar than the gate it mirrors (the `>= 0.5` partial arm requires disk-valid output; this one does not, hence the stricter bar).
- The grace wrap is kept for sibling-arm consistency; for a certified PASS the report carries no remediation struct, so `_remediation_fingerprint` is empty and the grace is inert (and if a remediation IS present, D1-grace may exempt it).

### D5 — W1(iv) claim-based rescue tier: **deferred** (see §Open design decisions #2)

### D6 — W2: first-draft template-read guard (wave-68-family breaker + truthful redirect)

All changes in filesystem_tools.py except one line in subagents.py. **Zero prompt-builder changes.**

1. **Breaker-dict keys** (`_WRITER_LOOP_BREAKERS` `:159-173`): `template_read_calls` (0), `template_read_nudged` (False), `template_read_gate` (False = disarmed). Reset in `reset_writer_loop_breakers` `:247-259` — signature gains an optional kwarg `template_read_gate: bool = False` (existing callers unaffected; the full-dict pin test at tests/test_wave68_writer_loop_breakers.py:256 is updated in the same commit — wave-51 rule).
2. **Arming** (subagents.py, one line in `create_code_writer` `:926-928`):
   `reset_writer_loop_breakers(template_read_gate=(embed_kind or "draft") == "file")`
   → arms for **file-kind windows only** (first-draft, graph.py:9493); draft-kind fix cycles, finisher and escalation windows are byte-identical.
3. **Intercept** in `read_file`, after `_enforce_root` (`:817-819`) and **before the `open()`** (a 100K read is never taken just to be discarded). Condition (all required): gate armed AND resolved path under `<root>/templates/` AND basename endswith `.py` AND `not line and not offset` AND `os.path.isfile(safe)`. Untargeted whole-file template reads then return the pointer text (no file content) and count 1. Targeted `line=`/`offset=` span reads: **content returned untouched** (wave-59 C2 honesty preserved — the spans are legitimately reachable), counted 1 each for the breaker.
   Pointer text (lives in filesystem_tools, NOT a builder; wave-59-C2-consistent — points at spans, does NOT claim in-prompt):
   ```
   [TEMPLATE READ REDIRECTED] templates/<name>.py is <N:,d> chars. This window's
   embed already carries its HEAD and TAIL with a line-span map; whole-file reads
   are not returned (they would flood context with bytes you already have). Read
   ONLY the span you need: read_file("templates/<name>.py", line=<span start>)
   (line= is a LINE number — the unit the span map and search_content report).
   If you already have what you need, write the draft (write_file).
   ```
4. **Nudge**: `WRITER_TEMPLATE_READ_NUDGE` (default 4), one-time latch, appended by the same read path — "[SYSTEM] Progress note: N template reads this window … sustained template re-reading ends this window (WriterTemplateReread)."
5. **Breaker**: `WRITER_TEMPLATE_READ_CAP` (default 8) → new class `WriterTemplateReread(RuntimeError)` raised in `check_writer_loop_breakers` (`:267-303`), added to `WRITER_LOOP_BREAKER_CLASSES` (`:199-204`) — the pre-model hook (subagents.py:1767-1769) and the `[LOOP-BREAKER]` emitter (graph.py:9666-9670) pick it up with **no further wiring**. Inherits the wave-68 contract: not a window-death strike; draft-protection hands any on-disk draft to the tester. A new pin test asserts the class is absent from the window-death classifiers.
6. **Kill switch semantics**: `WRITER_TEMPLATE_READ_CAP=0` (verbatim env, `_breaker_env_int`) disables the whole gate — intercept, counter and breaker — restoring today's byte-identical `read_file`. Cap values are read at call time (test-tunable), same as the wave-68 family.

**Cap reconciliation** (decision #4): blast-radius said 3 (untargeted reads), necessity said nudge at 6-8 total. Resolved: the intercept makes untargeted reads context-free but **not turn-free** — in the 90-120s/turn regime each read is still ~2 minutes of wall, so 20 reads ≈ the 2585s wall regardless of context cost. Hence: untargeted reads are made harmless individually (pointer text) and the **counter guards total template reads (untargeted + spans)** — the excess-span-read vector — with nudge 4 / cap 8. 8 = ≥2x the largest legitimate first-draft span budget (head+discovery+extraction+CLI spans of the 103.5K two-phase template ≈ 4-6) and 2.5x below the 20+ prod signature. Both thresholds env-tunable.

### D7 — W3: cached-rung failure re-opens the skipped cheap prefix

Two-pass restructure of the main escalation loop (`:712-750`), loop body unchanged, shared `nonlocal` state. Env helper (explicit per critique #8; **default-ON deny-set** — idiom asymmetry with D1/D4 is deliberate: D7's change is recovery of measurements the cache suppressed, not a leniency flip):

```python
def _ladder_restart_enabled() -> bool:
    """[wave-71 W3] SCRAPER_PROBE_LADDER_RESTART; default ON. Only
    0/false/no/off (case-insensitive) disables."""
```


```python
_cached_rung_failed = False
# ...inside the pass-0 body, after result = _try_single_step(...):
if result is None and cached and step_name == cached.get("method"):
    _cached_rung_failed = True

for _pass in (0, 1):
    if _pass == 1:
        if (method_1 or not _cached_rung_failed or skip_to <= 0
                or not _ladder_restart_enabled()
                or not_found_status or throttle_wait is not None):
            break
        _log_probe_step(
            f"cached rung {cached.get('method')} failed — re-opening "
            f"{skip_to} skipped cheaper rung(s) (fresh measurements)"
        )
    for i, (step_name, proxy_tier) in enumerate(ESCALATION_STEPS):
        if _pass == 0:
            if i < skip_to:
                continue                     # today's skip, unchanged
        else:
            if i >= skip_to:
                continue                     # post-cached rungs were measured in pass 0
        # ... existing loop body, byte-identical ...
```

- Triggers **only** when: the cached rung itself was measured and failed this run, `skip_to > 0` (a prefix was actually skipped — rung-0 caches make this a no-op), pass 0 produced no method, and neither wave-21 T5 (`not_found_status`) nor wave-33 C1a (`throttle_wait`) fired. One restart pass; no looping.
- The cached rung is NOT re-tried (it failed moments ago; its outcome is already in `methods_tried`/`rung_outcomes`).
- Respects `max_steps`/`attempts` automatically (the cap check is inside the body) — the intake bounded path just gets ≤ `skip_to` extra attempts.
- Fail or succeed, the existing tails are untouched: a pass-2 success returns via `_handle_success` (+ cache write); a pass-2 all-fail lands in the same wave-55 H1 honest tail with a **more complete census** (the prefix rungs now appear in `rung_outcomes`) and the same field-scoped negative cache writes (`:850-886`).
- Always-on with kill switch `SCRAPER_PROBE_LADDER_RESTART` (env read at call time; only "0/false/off" disables). Restart is **unconditional on cached-rung failure** — not browser-rung-only — because the prefix is by construction cheaper than the cached rung (`ESCALATION_STEPS` order verified), so re-measuring it is the cheapest possible recovery regardless of which rung the cache named (a cached `fingerprint_chrome_datacenter` at index 4 that fails still leaves rungs 0-3 unmeasured).

---

## Open design decisions — all 6 resolved

**1. W1(ii): `_narrowed` scope-add vs compare-against-this-run.** → **(a) scoped**: add `search_term` only. (b) is more truthful per the necessity critic but cannot carry the gate's purpose: a this-run comparison is blind to discovery regression (job-10: 3,616 → 68 — when discovery regresses, this run's discovered count regresses with it, so extracted-vs-discovered stays clean). (b) would also need a this-run discovery-count signal the router does not have today. (a) is one token, keeps the job-10 class fully gated, and both arms get pin tests. Navigation-with-query needs no new arm: no query state key exists (verified) and a narrowed navigation run already carries `scope_value`.

**2. W1(iv): tester schema enforcement vs field_coverage rescue tier.** → **Neither in v1; b-lite (D4) carries the fix.** (a) is rejected for v1: the tester prompt is pinned by five suites (test_cli_contract_prompt.py:250, test_wave22_tester_dead_sample_contract.py:37, test_wave25_root_causes.py:100, test_wave55_server_side_stamps.py:120-125, test_wave55_router_truth_gates.py:849) — a schema change is same-commit churn across five files for no traced-instance advantage. (b) is deferred, not rejected: the only traced instance (712) is a **certified** PASS (ready=true), which D4 rescues from the verdict itself with no claim-reading at all; a `field_coverage`-based tier would relax a ground-truth-gated path on the strength of an LLM claim — the exact claim class that caused prod 1219 (tester said price coverage 100% while all 10 artifact rows had `price=None`, the warning baked into `_core_field_zero_coverage`'s docstring `:1147-1156`). A claim-based leniency needs its own traced instance before it earns a veto-adjacent seat. Deferred with revival condition: a prod log showing a NEEDS_FIXES/FAIL terminal at exhausted budget whose `results.field_coverage` counts certify ≥min_count core-populated rows that no rescue arm could see.

**3. W1(b-lite): rescue-arm route + exact hard-veto list.** → **Confirmed: rescue arm, not a new interrupt** (D4). Route = `field_confirmation` under skip_approvals (straight to `run_execution`, field_confirmation.py:451-452 — unattended prod jobs execute, they do not park) else `human_approval`; both wrapped in the sibling `_terminal_after_retest_check`/`_terminal_after_grace_check` pair. Hard-veto list confirmed as: `contract_bad`, `missing_core` (effective, post-D1), `_det_blockers`, plus the earlier-returning terminals (dead-store, infra-park, fast-fail). Deliberate non-vetoes: `high_severity`-only, `_count_regression`, `_volume_reason`, `_cov_reason` — each has already consumed its fix attempts by exhaustion, and vetoing on them reproduces the exact zero-execution disease D4 exists to kill. The count-regression concern (ship a crippled scraper) is handled by measurement (R4) and by D2 removing the spurious-regression source; a true regression on a full-catalogue navigation run is normally tester-FAILed and so never enters D4.

**4. W2: cap values + counter scope.** → Nudge 4 / cap 8, counter covers **all** template-path reads (untargeted + targeted spans) in armed (file-kind) windows; untargeted reads additionally get the zero-content redirect. Reasoning in D6: the redirect fixes the context cost, the counter fixes the **turn** cost (90-120s/turn × 20 reads ≈ the wall — the intercept alone does not prevent the wall). 8 keeps ≥2x headroom over the largest legitimate span budget and fires ~2.5x below the 20+ prod signature, well before WRITER_MAX_TIMEOUT (2700s) and before the coarse wave-68 pre-write breaker (80 calls).

**5. W3: kill-switch name + restart condition.** → `SCRAPER_PROBE_LADDER_RESTART` (default on; "0/false/off" disables), restart on **any** cached-rung failure with `skip_to > 0` — not browser-rung-only (D7: the prefix is strictly cheaper than the cached rung by ladder order, so the recovery is the same and cheaper regardless of the cached rung's flavour; conditioning on `_classify_method` would add vocabulary coupling for no benefit).

**6. Single commit vs per-candidate commits.** → **One commit for the wave** (repo precedent: wave-70 landed as one commit; the gate baseline stays atomic and the wave's tests are mutually referential). Per-candidate rollback is provided by kill switches: `SCRAPER_FIELD_UNAVAIL_EXEMPT=0` (D1+D1-grace), `SCRAPER_TERMINAL_PASS_RESCUE=0` (D4), `WRITER_TEMPLATE_READ_CAP=0` (D6), `SCRAPER_PROBE_LADDER_RESTART=0` (D7). D2 and D3 ship always-on (justified: D2 is a one-token scope-narrowing of an existing gate with both arms pinned; D3 is a text-gated classification whose retest consumer is already capped at 2 with backoff — neither has a failure mode a switch would meaningfully bound). Implementation sequence is still W1 → W2 → W3 with tests-first per candidate so a critique-ordered partial landing remains trivial.

---

## Interactions with standing protections (verified safe)

- **wave-55 GAP-1a ship-guards (jobs 1219/1227)**: the six veto sites keep their structure and their `_scraper_has_real_items`/`_scraper_produced_valid_output` floors; D1 only swaps the veto-driving variable for the effective one and requires the analyzer's documented-unavailable evidence (which 1219/1227 lacked — their analyzer mapped price to a source, it did not document unavailability). With `SCRAPER_FIELD_UNAVAIL_EXEMPT` unset the sites are byte-identical. `test_f15_ground_truth.py:180` (override condition) and the truth-gate suite build states with no documented-unavailable evidence → green unmodified; both are still updated in-commit with an explicit "exemption does not fire without the contract" pin.
- **wave-66 hollow-pass + false junk-bar**: D4 sits below the dead-store short-circuit and the junk-bar gates; a certified PASS with junk rows still fails `_det_blockers`/dead-store. No junk-bar suite touches the exhausted certified-PASS shape.
- **wave-67 L2 clean-pass gate** (`:3164-3188`): D4 returns before the classify arms; the L2 latch is unaffected. CORRECTED per critique #5: a D4-rescued job does **NOT** latch `clean_pass_seen` — `_pass_terminal_update` (field_confirmation.py:26-44) deliberately skips latching at retry ≥ MAX; post-rescue shortfalls recycle the full ladder via `_route_after_execution` (graph.py:6957). Verified behavior, by design — noted so the L2 suite's expectations aren't misread during TDD.
- **wave-32 remap denial / `_remap_proven_dead`**: untouched; D1's helper sits beside it sharing the same entries-dict read but a disjoint vocabulary (boolean vs string-verdict).
- **wave-22 remediation grace (15 pins)**: non-exempt paths byte-identical — the D1-grace arm only fires when the remediation names a documented-unavailable field AND the env switch is on.
- **wave-70 patch policy** (commit 5d7e39d, merge PARKED): W2 does not extend repair policy and does not touch `_w24_fix` windows; "non-fix cycles arm NOTHING" stays literally true — W2 arms a *different* thing (a read gate) in a *different* window kind (file-kind first-draft), which is exactly the lane wave-70 excluded. test_wave70_* (5 files) untouched.
- **wave-68 breaker hygiene**: W2 rides the existing reset seam (`create_code_writer`) and the existing raise-in-node/emitter plumbing; new class inherits not-a-strike. The only same-commit pin change is the full-dict reset assertion (:256).
- **wave-60 marker hygiene / sidecar divert**: W2 intercepts by *path*, not by arg content — marker-trap counting and sidecar logic upstream of it are untouched.
- **wave-59 embed diet / wave-25e embed redesign**: the W2 pointer text supplements (never contradicts) `_do_not_read_note` — both say "spans, not whole file". No builder text changes, so the :412-445 vocabulary pins are untouched by construction.
- **wave-69 prefix stability**: W2 mutates tool *replies*, never per-turn prompts. The template_read_gate is set once per window at construction (build-time, like embed_kind itself) — no per-turn mutation.
- **Probe contract (CLAUDE.md "Probe Caching")**: D7 does not change when probing happens or what gets cached — `check_accessibility` still probes once per job; D7 only re-measures rungs **within** that single probe when the cache mis-predicts. `_probe_cache_note` telemetry and ProbeCache row semantics untouched.
- **wave-33 throttle park / wave-55 H1 honest tail / wave-21 T5 404 gate**: all three guards are checked before and after the restart pass; a parked or 404-terminated ladder never re-opens the prefix.
- **wave-52 zombie latch / WRITER_MAX_TIMEOUT**: untouched; W2 reduces how often they are *reached*.

---

## TDD plan (tests FIRST, red → green; wave-51 rule: pin edits in the same commit as the behavior change; source-inspection wiring tests count comments)

New files (conventions per tests/test_wave68_writer_loop_breakers.py: `sys.path` insert + `DJANGO_SETTINGS_MODULE` + `django.setup()`, pytest style):

1. **`tests/test_wave71_field_unavail_exempt.py`** (W1(i) + grace)
   - Red-phase list:
     - evidence truth table for `_field_documented_unavailable` (CORRECTED bar): entry present + NO anchor (selector/api_path/jsonld_key/attribute falsy) + notes non-empty + no live-render verdict → True; anchored entry (any anchor key set) → False even with notes (1219/1227 guard); `tested is False` (UNPROVEN marker) → False even with notes; string verdicts ("verified"/"empty"/"skipped") → False; string `"false"` + notes + no anchor → True (accepted literal, cannot collide with verdicts); `tested=False` with EMPTY notes → False; `resolved_value` set → False; missing entry → False; env off → False.
     - kill switch: `SCRAPER_FIELD_UNAVAIL_EXEMPT=0` → the veto sites and the severity escalation are byte-identical (route assertions on a 1637-shaped state).
     - 1637 shape: analyzer-documented price unavailable (contract-shaped entry: no anchor, notes naming 3 sampled codes) + artifact rows with null price + tester PASS 0.95 ready=true → routes `field_confirmation` (today: `code_writer` via refine-fix).
     - all-dead-columns pin: dead columns = {price (exempt), title (NOT exempt)} → gate STAYS CLOSED (R1 kill — user field order cannot mask a real title bug); both dead columns exempt → gate open.
     - FAIL-verdict shape: same evidence, tester FAIL/ready=false, budget remaining → still NOT rescued (confident-fail veto intact); at exhausted budget → `field_confirmation` via effective gate, with rows satisfying `_scraper_has_real_items` (title + non-bookkeeping field populated — fixture requirement per critique #4; verify the floor's actual definition in src/content_types.py:501/520-538 when writing the fixture).
     - ship-guard intact: rows with null title (no `_scraper_has_real_items`) → every arm unchanged even with the exemption.
     - override-list pin: `_count_regression`/`_contract_bad`/`_det_blockers` still veto the override with the exemption active.
     - access-wall pair pin: :2709/:2717 swap together — exempted missing_core no longer fires the access-wall rescue AND the honest log row moves to `field-unavail-exempt` (no silent arms).
     - grace: remediation naming a documented-unavailable field does not re-arm `_terminal_after_grace_check`; a non-exempt remediation still does (all 15 existing grace pins stay green).
     - source pin: the exemption helper contains the anchor-free read, the notes requirement, and the string-verdict exclusion (comment counts).
2. **`tests/test_wave71_count_regression_scope.py`** (W1(ii))
   - 714 pin: `input_mode="search_term"`, prior 9,845, extracted 20 → `_count_regression is None` → PASS arm reachable.
   - job-10 pin: `input_mode="navigation"`, no scope, prior 3,616, extracted 68 → `_count_regression` truthy → PASS arm skipped (true regression still gated).
   - unchanged arms: `firstn`/`filter`/`scope_value`/`url_list`/`list_page` still narrow; `tested_n <= 5` still never trips.
3. **`tests/test_wave71_launch_failure_classifier.py`** (W1(iii))
   - **Grounded pins (critique #1 — real prod text)**: `pthread_create: Resource temporarily unavailable (11)` → `("retest", …)` (the actual 1637 seq 195/197/201 text); "Failed to launch chromium" → retest; "Target page, context or browser has been closed" → retest; "Executable doesn't exist" → retest; "Timeout 30000ms exceeded during browserType.launch" → retest (anchored launch form).
   - negative pin: "Timeout 30000ms exceeded" mid-navigation (no launch anchor) → NOT the launch arm (today's timeout/strategy classification unchanged).
   - ordering pins: selector crash still classifies "scraper" when no launch text (test_w8:133 crash text verified safe by critique); throttled 429 and navigate_unavailable arms unchanged (existing w8/wave-22 pins stay green unmodified).
   - state-independence: `classify_test_failure(report, strategy)` (two-arg, graph.py:6125 shape) produces the same verdict.
   - route-level: a retest-classified launch failure does not advance `test_retry_count` (router returns `code_tester`; the `:9164-9175` bump is upstream-unreachable).
   - conversion pin: third launch failure (retest cap) → `"scraper"` (existing honest degradation).
   - source pin: `_LAUNCH_FAILURE_RE` defined in route_after_testing.py; `browser_http._INFRA_MARKERS` unchanged (guards the rejected alternative).
4. **`tests/test_wave71_terminal_pass_rescue.py`** (W1(iv))
   - 712 shape: exhausted budget (retry ≥ MAX — the only way the insertion point is reached, critique #9) + PASS 0.90 + `ready_for_execution=true` + no readable rows (yield only in prose) + skip_approvals → `field_confirmation`; without skip_approvals → `human_approval`.
   - hard-veto pins: `contract_bad` → not rescued; `missing_core` (no exemption evidence) → not rescued; `missing_core` WITH documented-unavailable evidence → rescued (D1 composition); `_det_blockers` → not rescued.
   - non-veto pins: `high_severity`-only issues do NOT block the rescue at exhaustion; truthy `_count_regression` non-veto pin uses **`navigation` input_mode** (post-D2 a search_term job cannot set `_count_regression` — D2×D4 fixture dependency, critique #13; the residual risk of a regressed search_term certified-PASS auto-executing at exhaustion is R4 + R13, recoverable via `SCRAPER_TERMINAL_PASS_RESCUE=0`).
   - bar pin: PASS 0.80 (< MIN_CONFIDENCE_PASS) → not rescued; `ready_for_execution=False` → not rescued; in-budget PASS → unchanged route (arm is exhausted-only).
   - kill switch: `SCRAPER_TERMINAL_PASS_RESCUE=0` → cleanup exactly as today.
   - placement pin: absent-draft and park-unhealthy arms still win over the rescue (source-order assertion).
5. **`tests/test_wave71_template_read_guard.py`** (W2)
   - arming: `create_code_writer(embed_kind="file")` arms the gate; `embed_kind="draft"` (and default) leaves it disarmed; all three invocation seams reset it.
   - intercept: untargeted `read_file("templates/big_template.py")` in an armed window returns the pointer text, zero file bytes, `template_read_calls == 1`; pointer text asserts `"line=<" ` span phrasing present and `"in your system prompt"`/fully-in-prompt claims ABSENT (wave-59 honesty).
   - untouched pin: same call in a disarmed window returns today's head+tail+SNIPPED bytes byte-identically; targeted `read_file(path, line=N)` returns real content in both window kinds; non-templates paths and non-.py files never intercepted; nonexistent template path still returns "File not found".
   - breaker: cap-1 (env) → `check_writer_loop_breakers` raises `WriterTemplateReread`; class in `WRITER_LOOP_BREAKER_CLASSES`; NOT in the window-death strike classifiers (source pin); nudge fires once at the nudge threshold; successful write resets the counter (`_reset_progress_streaks`).
   - kill switch: `WRITER_TEMPLATE_READ_CAP=0` → no intercept, no counting, no raise (byte-identical tool).
   - same-commit pin update: **tests/test_wave68_writer_loop_breakers.py:256** — the full-dict reset assertion gains the three new keys.
6. **`tests/test_wave71_probe_ladder_restart.py`** (W3)
   - core pin: cache names `playwright_residential` (index 13); that rung fails and all later rungs fail (browser-service storm) → pass 2 runs `direct_http`…`fingerprint_safari184_residential` (indices 0-8); a pass-2 success returns it as `method_that_worked` and writes the cache.
   - no-op pins: cache at index 0 → no restart (nothing skipped); cached rung SUCCEEDS → no restart; no cache → no restart; pass-0 already found a method → no restart.
   - guard pins: 404 terminal (`not_found_status`) and 429 park (`throttle_wait`) suppress the restart; `max_steps` shared across passes (intake bound respected).
   - honesty pins: all-fail tail still `probe_failed` with a census that now includes the prefix rungs; negative cache writes (`:850-886`) unchanged; `_probe_cache_note` graph telemetry untouched (source pin).
   - kill switch: `SCRAPER_PROBE_LADDER_RESTART=0` → `if i < skip_to: continue` semantics byte-identical.

Same-commit pin updates beyond #5's :256: tests/test_f15_ground_truth.py:180 and tests/test_wave55_router_truth_gates.py (add the "no documented-unavailable evidence → exemption does not fire" assertions beside the existing override-condition pins — the existing tests themselves stay green); tests/test_wave22_remediation_grace.py (new exempt/non-exempt pair appended; the 15 existing tests unmodified).

**Must stay green unmodified** (consolidated from both critics, all verified present in tests/): test_wave22_remediation_grace.py, test_wave55_router_truth_gates.py, test_f15_ground_truth.py, test_wave67_l2_clean_pass_gate.py, test_wave32_remap_denial.py, wave-50/51/66 junk-bar suites, test_wave32_probe_cache_truth.py, test_wave55_probe_honest_tail.py, test_wave21_probe_not_found_ladder.py, test_probe_ladder_full_rungs.py, test_wave19_probe_env_identity.py, wave-33 suites (tier_a…tier_e), test_wave22_forced_retest.py, test_w8_throttle_tolerance.py, test_wave68_writer_loop_breakers.py (minus the :256 dict pin), test_wave60_marker_hygiene.py, test_wave25e_embed_flip.py, test_wave25e_embed_redesign.py, test_wave59_embed_file_diet.py, test_wave70_* (5 files), test_draft_first_nudge.py.

Gate: `cd /app && PYTHONPATH=/app:/app/webapp python -m pytest tests/ -q` in container (path corrected per critique #7 — flat `tests/`, no `tests/webapp/tests/`); wave-70 baseline 5,817P / 2S / 1XF EXIT=0. Commit attribution `Co-Authored-By: Claude Code <noreply@anthropic.com>`.

---

## Rollout & measurement

- Local: full gate EXIT=0 → restart worker → fire each shape once (1637 shape via an analyzer report carrying `tested:false` price + null-column output; 714 shape via a search_term job against a site with a large prior; W2 via a first-draft window on the 103.5K two-phase template; W3 by pointing a probe at a domain whose cache names a browser rung while browser-service is storming).
- Prod: EB sync → user merge → 2 prod jobs per fix class before judging bars.
- Bars (per fix, all read from `[CASCADE]` / `[LOOP-BREAKER]` / `[PROBE]` SessionLog rows — every new arm logs):
  - **W1(i)**: every `field-unavail-exempt` row must be followed by `field_confirmation` (PASS shape) or an exhausted rescue (FAIL shape), never by `refine-fix`; writer calls on documented-unavailable runs ≤ 40 (vs 1637's 185) and input tok ≤ 2M (vs 9.6M); zero `cleanup 0 rows` outcomes in the class.
  - **W1(ii)**: zero `count-regression` cascade rows on `search_term` jobs; `navigation` count-regression rows unchanged in volume (the gate must not go blind — measured, not assumed).
  - **W1(iii)**: launch-failure cycles log `action=retest` with `retry` flat across the cycle; a site with a genuinely broken browser env shows ≤2 retests then the honest code-fix conversion.
  - **W1(iv)**: every `terminal-pass-rescue` row's job reaches `run_execution` (skip_approvals) or a human decision; product_count of executed rescue jobs recorded vs the site's prior (regression-shipping watchdog for decision #3).
  - **W2**: first-draft `[WRITER-EMBED] mode=bounded template=file` windows show drafts written (non-zero `write_file`) in ≥ the pre-wave rate; INVOKE-TIMEOUT-at-2585s count on file-kind windows → ~0; any window with ≥8 template reads ends with a named `[LOOP-BREAKER] WriterTemplateReread` row instead of a wall-clock death.
  - **W3**: during browser-service degradation, probe all-fail (`probe_failed`) rate on cache-hitting domains drops; `re-opening N skipped rung(s)` rows appear and their successes are the direct recovery evidence; probe wall-time on healthy domains unchanged (no restart fires without a cached-rung failure).
- Rollback: the four env switches (decision #6), no redeploy.

## Scope honesty (what this wave does NOT cover)

- **Same-template rerun ladder after writer death** (route_after_testing.py:2972-2998 absent-draft regeneration ≤3x into the same template, ~43 min each) — bounded, out of v1 (Row 68). W2 reduces how often a dead window occurs but not the rerun ladder itself.
- **probe_page agent-tool single-rung cache hit** (probe_tools.py:1191-1208) — agent-level verdict vector, not adopted by consensus; deferred unless the critique revives it with a job-terminal trace.
- **Confident-fail veto vs the exemption** (route_after_testing.py:2642-2647): a FAIL+ready=false verdict with a documented-unavailable field still burns its remaining ≤2 cycles before the effective gate rescues it at exhaustion. Follow-up candidate with its own prod trace.
- **Tester prompt / schema changes** (D5 deferral): `sample_products` stays absent from the tester contract; prose-buried yield on non-certified verdicts remains invisible.
- **Strategy-switch dedupe (C4)**: killed, revival condition on ledger Row 68.
- **A this-run discovery baseline for the count gate** (the W1(ii) option (b) half): needs new plumbing; the all-time-best prior remains the baseline for the classes that stay gated.

## Residual risks (honest)

- **R1 (D1, order dependence) — KILLED by critique fix #4**: the effective gate now requires EVERY dead column (recomputed via `null_core_columns`) to pass `_field_documented_unavailable`; price-before-title user field order can no longer mask a real title bug (price-exempt + title-not → gate stays closed). Fail-closed when the dead list cannot be recomputed.
- **R2 (D1, analyzer error)**: a wrong documented-unavailable claim ships nulls with a gap note instead of fixing a real mapping. Bounded: the anchor-free requirement (a mapped field never exempts), the notes requirement, `tested:false` (unproven) never fires, field_verification string verdicts always disqualify, the gap rides the existing `field_confirmation` honest payload, and `SCRAPER_FIELD_UNAVAIL_EXEMPT=0` restores the ship-guards.
- **R3 (D2)**: a search_term job whose query is so broad it should cover the catalogue loses the regression signal. Accepted: query runs are inherently bounded subsets; the navigation class (job-10) stays fully gated and its row volume is a measurement bar.
- **R4 (D4)**: an exhausted certified-PASS with a true discovery regression auto-executes under skip_approvals and ships a small catalogue. Mitigations: D2 removes the dominant spurious-regression source; the `terminal-pass-rescue` row + executed `product_count` vs prior is the watchdog bar; the switch restores cleanup. Weighed against the alternative — 712/714's zero execution — the wave's premise favors execution-with-record.
- **R5 (D3, false positive)**: a draft that catches and re-emits browser errors could match the launch regex and earn ≤2 budget-free retests before the honest code-fix conversion. Bounded by the retest cap; no unbounded path.
- **R6 (D6, cross-job cell)**: the template gate rides the module-global breaker dict, shared across concurrent jobs in-process — the exposure the wave-68 family already accepted (documented at filesystem_tools.py:155-157). Either direction of cross-window inheritance is bounded: a draft-kind window inheriting the armed gate pays truthful pointer reads + can trip the cap (≤8 reads, not a strike — wording corrected per critique #14); a first-draft window inheriting the disarmed gate gets today's behavior. Local ≤2 concurrent jobs.
- **R7 (D6, legitimate span-heavy drafts)**: a first draft legitimately reading >8 template spans trips the breaker. Mitigation: env-tunable cap; the nudge at 4 warns first; a breaker death is not a strike and draft-protection still hands any on-disk bytes to the tester.
- **R8 (D7, latency)**: a doomed domain pays up to `skip_to` extra PROBE_TIMEOUT-bounded rungs once per job. Bounded by the single restart pass, the shared `max_steps`, and the 404/throttle suppressors.
- **R9 (evidence)**: 712's cycle-4 blocking condition is attributed, not proven — the log shows PASS 0.90 ready=true → cleanup, but which condition skipped the PASS arm (high_severity vs count_regression vs volume) is inferred. D2/D4 attack it from independent directions so the fix does not depend on the attribution being exact.
- **R13 (D2×D4, critique #13)**: post-D2 a regressed search_term certified-PASS auto-executes at exhaustion (its count-regression signal can no longer exist to veto anything). Recoverable only via `SCRAPER_TERMINAL_PASS_RESCUE=0`; the navigation class keeps the gate and its row volume is a measurement bar.

## Critique trail

### Round 1 — adversarial fork (2026-11-10): verdict **SOUND-WITH-FIXES**; all findings applied

Findings and their resolutions (full report preserved in session ledger Row 69):

1. [BREAK][MAJOR] D3's overlap pin could not pass its own regex; real 1637 crash text (`pthread_create: Resource temporarily unavailable (11)`) pulled from prod and regex grounded on it + anchored launch-timeout forms; negative pin added for mid-navigation timeouts. → D3 rewritten.
2. [MISSING][MAJOR] D1 evidence bar keyed to the UNPROVEN branch of the product-analyzer contract (`tested:false`+notes = "could not get 3 samples"; PROVEN = ≥3 samples named in notes). → D1 gate redesigned: anchor-free + notes + no live-render verdict; `tested is False` never fires; `not_available_fields` confirmed writer-improvised (nowhere in repo) — fixture encodes the contract shape.
3. [BREAK][MAJOR] D1 site list incomplete; :2709/:2717 are a pair (positive gate + veto); half-swap = silent arm; :2865 undecided; :3283 dead; redirect kwargs at :2828/:2891/:3116 keep raw value for truthful log text. → plumbing rewritten.
4. [REFUTED-CLAIM][MAJOR] D1 FAIL-shape buy overstated — the exhausted rescue also needs `_scraper_has_real_items` (title + non-bookkeeping). → claim corrected; TDD fixture requirement added.
5. [REFUTED-CLAIM][MINOR] D4/L2 bullet wrong — `_pass_terminal_update` does NOT latch at retry ≥ MAX. → corrected in D4 + interactions.
6. [REFUTED-CLAIM][MINOR] Veto site :3283 is dead code. → annotated dead; FAIL-shape pins driven through site 5.
7. [REFUTED-CLAIM][MINOR] Gate recipe path `tests/webapp/tests/` does not exist. → `tests/ -q`.
8. [MISSING][MINOR] `_terminal_pass_rescue_enabled()` / `_ladder_restart_enabled()` unspecified. → defined explicitly with idiom note (default-OFF allow-set vs default-ON deny-set asymmetry deliberate).
9. [RISK][MINOR] D4 `is_final_attempt` clause dead (five earlier-returning arms). → removed; exhaustion-only condition pinned.
10. [RISK][MINOR] String `"tested": "false"` fails boolean identity. → accepted literal, truth-table pinned.
11. [RISK][MINOR-MAJOR] R1 mis-scoped: core_judged_set returns USER field order (price-before-title makes masking live) and the PASS arm has no title floor. → all-dead-columns exemption kills R1.
12. [RISK][MINOR] D3 class is browser-death, not launch-only. → rationale reworded; still bounded by cap 2.
13. [RISK][MINOR] D2×D4: post-D2 truthy count_regression unreachable for search_term. → D4 non-veto pin uses navigation; R13 added.
14. [RISK][MINOR] R6 cross-window arm direction understated. → wording corrected.

Verified clean by the fork (key items): field_confirmation auto-approves to run_execution under skip_approvals (field_confirmation.py:451-470 + graph.py:14100-14103 Command routing) — the plan's central destination bet holds; D4 snippet variables all in scope at :3029; sibling wrap order matches; volume/det/count bounces fall through at exhaustion; D7 cached-var/cap-in-body/index-13 correct; WriterTemplateReread cannot match window-death classifiers; wave-70 disjoint by embed-kind; all must-stay-green suites exist (wave-33 = tier_a/b/c/c2/c3/d2/e); new cascade strings need no registration; run_execution sha freeze consistent with the rescue.

Pre-critique notes (round 0): the six resolved decisions above; D1's boolean-identity evidence bar (overtaken by round 1 finding 2); D4's non-veto list; D3's arm order; D6's counter including targeted span reads; D7's unconditional (non-browser-only) restart condition; the single-commit strategy; the must-stay-green list's one known same-commit pin (test_wave68:256). Anchor drift vs the synthesis found and corrected during verification: `_TRACEBACK_RE` :28-33 (not :34-39); the six veto sites include :2226 and :2717 which the synthesis omitted; route_after_testing.py:2972-2998 is the absent-draft arm (the synthesis's "same-template rerun ladder" label); the tester schema has no `sample_products` key (strengthens the D5 deferral).

### Critical Files for Implementation
- /mnt/d/John/u-ecom-scraper/webapp/agents/nodes/route_after_testing.py (W1 — D1/D1-grace at :97+/:2023-2059/:2196/:2363/:2650-2658/:3029; D2 at :2424-2428; D3 at :28-69/:298; D4 before :3031)
- /mnt/d/John/u-ecom-scraper/webapp/agents/tools/filesystem_tools.py (W2 — D6 at :159-173/:199-204/:247-259/:267-303/:794-915)
- /mnt/d/John/u-ecom-scraper/webapp/agents/subagents.py (W2 arming line in `create_code_writer` :903-938)
- /mnt/d/John/u-ecom-scraper/webapp/agents/tools/probe_tools.py (W3 — D7 at :418-425/:712-750)
- /mnt/d/John/u-ecom-scraper/tests/ (six new test_wave71_*.py files + same-commit pin updates)