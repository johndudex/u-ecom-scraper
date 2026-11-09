# wave-70 — Surgical Repair Contract (patch-enforced fix cycles)

Status: PLAN (critiqued — adversarial fork verdict SOUND-WITH-FIXES; all 7
fixes applied below)
Objective: cut repair-cycle cost/latency — production wthn job 1645 burned
main-path repair windows of 77 and 95 writer calls (6.2M / 9.5M input tok,
~1h each) on FULL REWRITES that made the tester verdict WORSE (0.82 → 0.50).
Repair cycles should be patches (~5-25 calls), not regenerations.

Blast-radius framing (why the win is bounded but real): with
MAX_TEST_RETRIES=2 a job has ≤2 main-path repair windows (1645's 77/95-call
windows match this) + optional finisher/escalation windows (excluded, see
Exclusions). Today every one of those windows can regenerate the whole draft.

## Evidence base (file:line anchors — path-corrected per critique)

- Soft guard today: `_apply_codefix_write_guard` bounces ONE bare `write_file`
  then admits the 2nd attempt; any non-empty `full_rewrite_reason` whitelists
  (`webapp/agents/subagents.py:2236-2288`, bounce `:2268-2274`, reason
  whitelist `:2261-2267`, second-bare admitted `:2275-2278`). The tool itself
  ignores the reason value (`webapp/agents/tools/filesystem_tools.py:918-931`
  — docstring says so explicitly).
- Guard arming gap: `_w24_codefix = _w24_fix and _eow_active`
  (`webapp/agents/graph.py:9318`) — and on NON-fix cycles the guard is
  **disarmed entirely** (`_apply_codefix_write_guard` returns tools as-is,
  subagents.py:2251-2252). This arming truth is load-bearing for D1.
- **Contradictory tail (root cause candidate #1)**: `scaffold_active` is False
  on every codefix cycle — proof chain: `_should_scaffold` (graph.py:6440-6461)
  returns False exactly when last_writer_template matches + draft parses,
  the same condition that sets `_eow_active` (graph.py:9281-9289) and arms
  `_w24_codefix` (:9318). So every armed repair cycle renders the else
  branch: "CRITICAL: You MUST call write_file to save the scraper…"
  (`subagents.py:6086-6092`) while Retry/Fix Mode says targeted edit
  (`.opencode/agents/code-writer.md:364-369`). The contradiction is
  co-extensive with guard arming — D3 aims at exactly the right text.
- Latch span: one nudge spans the main + syntax + CLI-fix windows of a cycle
  (`subagents.py:2244-2246`; pinned by `test_wave24_write_guard.py:107`).
  Policy is read at agent-BUILD time (`:2218-2220`, `:2251`) → any mid-cycle
  upgrade must go through a mutable cell (latch pattern), not a ContextVar
  re-set.
- Tester cannot scope patches: issues carry field/severity/affected_sample
  indices; tester is forbidden from reading the draft
  (`subagents.py:6585-6587`). Function targeting exists ONLY via
  `_failure_region_block` (12K pre-seed, 3 arms: field-mapping, traceback,
  discovery; `graph.py:8437-8590`, splice `:8593-8618`; fires on
  `_eow_active and _w24_fix`, `graph.py:9324-9326`).
- The deterministic "rewrite is legitimate" signal: tester
  `remediation.target ∈ {mapping, scraper, strategy}` with "when unsure,
  default to scraper" (`subagents.py:6621-6645`).
- **Routing nuance (M1)**: `target=mapping` does NOT route straight to the
  writer — `route_after_testing` sends it to `product_analyzer` remap
  (MAX_REMAPS-bounded) or `field_confirmation` when proven-dead
  (`webapp/agents/nodes/route_after_testing.py:3225-3272`); the writer only
  sees mapping cycles after remaps exhaust ([A5] fall-through,
  `route_after_testing.py:3263-3277`: "Routing through scraper_analyzer
  re-picks the SAME strategy and the writer regenerates from scratch
  (job 46: ~25 min of regenerate loops on a draft that was one targeted edit
  away)"). `target=strategy` cycles pivot to strategy switch where EOW is
  off — they never reach the writer via refine-fix (M6: D1's strategy rule
  is defensive only, dead in practice).
- Three `create_code_writer(` call sites: graph.py:9347 (main, stamped),
  :8738 (`[DRAFT-FINISHER]` wave-32/59 post-death repair), :8871
  (`[WRITER-PROGRESS-ESCALATION]` wave-60/66 converging-draft). Only the
  main site is stamped today → see Exclusions.
- Bounded embed: drafts ≥40K chars embed as head 20K + tail 20K + AST map —
  middle NOT in context (`webapp/agents/draft_context.py:29-32, 96-111,
  229-290`); middle edits require `read_file(line=)` (staleness contract).
- Seed is truncation-exempt; per-component caps load-bearing
  (`subagents.py:257-283`, exemption `:1207-1209`).
- Breakers: `WriterEditFixation` 10 rejected edits; `WriterNoProgress`
  40/80 reads; marker trap 6 (`filesystem_tools.py:215-244`).
- `test_retry_count` increments at writer-node re-entry
  (`graph.py:9057-9077`); `MAX_TEST_RETRIES=2`; exhausted →
  rescue/human_approval/cleanup (`route_after_testing.py:3282-3310`).
- Hash gates (operate on raw bytes — patch edits change sha, detection
  correct, no stamp-point changes needed): forced-retest sha1
  (`route_after_testing.py:1698-1712`), no-op-fix gate
  (`graph.py:11840-11855`, `:10148-10152`), execution sha256 pin
  (`webapp/scraper/services/run_execution.py:138-151`, `:1395-1412`).
- Telemetry plumbing (M2): `[LLM-CACHE]`/`[MODEL]` lines are per-call
  (`webapp/agents/llm.py:211-221, 831, 911`); nothing aggregates usage per
  window today. `in=` requires walking `result["messages"]` summing
  `usage_metadata` at the stamp site; `calls=` from message count in
  `_persist_agent_logs` input.

## Design

### D1 — Repair-policy gate (deterministic, three-valued, per cycle)

Computed in the writer node next to the existing W24 stamps
(`graph.py:9298-9320`, slotting in at the stamp-before-construction ordering
`:9319-9320`):

- `policy = "patch"` when: fix cycle (`_w24_fix`) AND EOW active AND draft
  parses AND `remediation.target ∈ {mapping, scraper}` AND kill switch on.
- `policy = "legacy"` for EVERYTHING ELSE — byte-identical to today:
  guard armed-v1 only where `_w24_codefix` is true today, unguarded where
  false (first-draft windows keep zero guard — no regression on the hottest
  path). Kill switch `WRITER_REPAIR_POLICY=off` forces `legacy` everywhere.
  (`target=strategy` lands in legacy; defensive branch only, since strategy
  cycles don't reach the writer via refine-fix.)
- Stored as **declared state field** `writer_repair_policy` (add to
  `webapp/agents/state.py` — undeclared pass-through keys are a documented
  dead-behavior trap) + a MUTABLE policy cell (latch pattern, not bare
  ContextVar) read at agent-build and updatable by the D2 fallback.

### D2 — Write guard v2 (subagents.py)

- PATCH policy: bare `write_file` of the draft is REJECTED **every time** —
  `full_rewrite_reason` NOT honored. **Deterministic fallback**: after
  2 bare-write rejections per CYCLE (counter lives with the per-agent-instance
  latch, which already spans main+syntax+CLI-fix windows,
  `subagents.py:2244-2246`), the mutable policy cell upgrades to
  "rewrite-authorized", logs `[REPAIR] fallback=rewrite-authorized`, and
  admits subsequent writes — preserving today's escape as an explicit,
  counted, logged decision instead of the default. Admitted writes still pop
  `full_rewrite_reason` before the underlying call (as today, `:2266`) —
  forgetting this double-passes the kwarg into the wrapper chain.
- LEGACY policy: today's semantics exactly (armed-v1 where `_w24_codefix`,
  unguarded otherwise). v1 latch/nudge behavior byte-identical.
- `edit_file` untouched (as today, `:2247`).

**Patch-specific nudge text (B1 fix)** — the existing `_REWRITE_NUDGE_TEXT`
(`subagents.py:2225-2233`) promises "re-issue with a non-empty
full_rewrite_reason … your NEXT write_file will go through". Under PATCH both
promises are false — reusing it manufactures the thrash this wave kills.
PATCH gets its own nudge: "On this repair cycle write_file is rejected;
apply the fix with `edit_file` (the failing region is pre-seeded above).
If a rewrite is genuinely unavoidable, persist and the harness will
authorize it." Additionally amend the `write_file` docstring
(`filesystem_tools.py:923-931`) to be policy-aware — the tool schema itself
currently advertises the reason escape on every call.

### D3 — Kill the contradictory tail (subagents.py:6068-6092)

- PATCH policy closing directive: "Apply the fix with `edit_file` only —
  `write_file` is blocked on this cycle unless the harness authorizes a
  rewrite after repeated attempts. Re-read ONLY the region you are editing
  (`read_file line=...`). `check_syntax`, then FINAL ANSWER."
  (Deliberately NOT an absolute block — B4: the baked-at-window-start tail
  must not contradict a mid-window fallback authorization, or the writer may
  conclude the environment is broken and end the window with zero writes.)
- LEGACY policy keeps the current "MUST write_file" text verbatim.
- `.opencode/agents/code-writer.md`: Retry/Fix Mode gains the same contract
  (targeted edit, ~15-call budget, no wholesale re-reads); step 2's
  `write_file` instruction gains "…on fix cycles with patch policy:
  edit_file only".
- No new components injected per-turn (prefix stability).

### D4 — Pre-seed stays the scoping brain (no new mechanism)

`_failure_region_block` (12K, 3 arms) remains the region provider; PATCH
windows rely on it + the bounded embed's AST map. No tester-schema change in
v1 (letting the tester read code is a bigger contract shift — deferred).

### D5 — `[REPAIR]` telemetry (wave-69 lesson: fixes must be provable)

On writer-window exit when `_w24_fix`, one SessionLog row:
`[REPAIR] cycle={test_retry_count} policy={patch|legacy} calls={ai-message
count} in={tokens_in} out={tokens_out} diff_lines={+a/-d}
verdict_in={prior confidence}`. Diff = difflib vs pre-window draft bytes.
`in=/out=` from NEW plumbing: sum `usage_metadata` across
`result["messages"]` at the node (per-call `[LLM-CACHE]` lines don't
aggregate — this is the aggregation). Shipped deviation (better than
planned): the fallback is NOT a field in the exit row — the guard emits a
dedicated `[REPAIR] fallback=rewrite-authorized` SessionLog line at the
MOMENT of authorization (exact timestamp, thread-safe via the closure cell
instead of plumbing the executor-thread state back to the node). The two
lines together give the full picture. `region_arms` dropped from the row —
the pre-seed arm is already visible in the seed log; no duplicate.

### D6 — Exclusions (explicit, by design)

- **Finisher windows** (`graph.py:8738`) and **escalation windows**
  (`:8871`): stay legacy/unguarded — death recovery and converging-draft
  escalation want freedom. They are repair-class windows that can regenerate
  whole drafts; follow-on candidates once `[REPAIR]` telemetry quantifies
  their cost. Named here so the plan doesn't silently claim more than it
  does.
- Non-fix cycles: zero behavioral change (the D1 truth-table test pins that
  nothing arms).
- Retry counting, cascade arms, MAX_TEST_RETRIES, human-approval routing.
- Truncation hook / wave-69 prefix discipline (seed built once per window).
- Breaker thresholds (fixation 10 / no-progress 40-80 stay as backstops).
- Tester schema, sample counts, discovery re-runs (lever #4, separate).
- Convergence guard (lever #2 — separate; this plan adds only the telemetry
  that would drive it).

## Interactions with standing protections (verified safe)

- wave-58 arg-stubbing: untouched; write/edit args still stub in history.
- wave-60 marker hygiene + sidecar divert: untouched; F821 gate unchanged.
- wave-32 freeze/salvage + scaffold: scaffold implies write-mode → policy is
  legacy there (no scaffold window can be patch-blocked). Pin tests
  test_wave67_w3_scaffold.py:294/307 assert the "You MUST call write_file"
  branch — updated in the same commit (see TDD).
- wave-69 prefix stability: seed built once per window; policy changes seed
  CONTENT between windows (fine — cache is per-window-prefix). Trimmer tests
  use synthetic seeds; no tail-byte pins there.
- Hash gates: no stamp-point changes; patch windows stamp the same fields at
  the same points (tests below pin this).

## TDD plan (tests FIRST; edit existing tests in the same commit as the
behavior change — wave-51 rule)

1. `tests/test_wave70_repair_policy_gate.py` — truth table: patch
   derivation (fix+EOW+parses+target∈{mapping,scraper}); **non-fix cycles
   arm NOTHING (regression guard — first-draft windows keep zero guard)**;
   kill switch → legacy everywhere; `writer_repair_policy` declared in
   state.py; mutable-cell (not ContextVar) wiring.
2. `tests/test_wave70_write_guard_v2.py` — PATCH: bare write rejected on
   every attempt until 2-per-CYCLE fallback (counter spans main+syntax+CLI
   windows); fallback upgrades mutable cell + logs; reason NOT honored in
   PATCH, popped correctly on admitted writes; LEGACY: v1 semantics
   byte-for-byte; edit_file always passes; kill switch restores v1.
3. `tests/test_wave70_patch_nudge_and_docstring.py` — patch nudge text makes
   NO reason-escape and NO "next write will go through" promise; points at
   edit_file + harness authorization; `write_file` docstring policy-aware.
4. `tests/test_wave70_patch_tail.py` — tail branches by policy; PATCH seed
   contains no absolute "write_file is BLOCKED" (harness-authorization
   phrasing); LEGACY seed unchanged (snapshot).
5. `tests/test_wave70_repair_telemetry.py` — `[REPAIR]` row on `_w24_fix`
   exits; fields present incl. aggregated tokens_in (usage_metadata sum
   plumbing test); diff vs pre-window bytes; absent on non-fix windows.
6. Same-commit updates: `test_wave24_write_guard.py` (v2 semantics),
   `test_wave67_w3_scaffold.py:294-307` (scaffold/write-mode branch pins),
   `test_job79_watchdog_redrive_draft.py` (extracts `_writer_tail`).
7. Must stay green unmodified: wave-25e embed suites, wave-69 prefix +
   telemetry, wave-60 sidecar/marker, wave-58 convergence, wave-68 breakers,
   cascade honesty suites, `test_wave32_eow_diet`, `test_draft_first_nudge`
   (fix-cycle stand-down).

## Rollout & measurement

- Local: full gate (baseline ~5,776P + new tests) EXIT=0 → restart worker →
  fire the wthn shape (forces a repair cycle by the same 43-sample path) →
  verify `[REPAIR]` rows + calls/diff bars.
- Prod: EB sync → user merge → two prod jobs (one repair-heavy target).
- Bars (segment by remediation.target per M1): PATCH cycles ≤30 calls and
  ≤2.5M input tok (vs 77/95 and 6.2M/9.5M); repair cycle wall ≤20 min on
  prod; no pass-rate regression (e2e + prod verdicts); fallback-authorized
  rewrites ≤1 per cycle and logged; kill switch restores exact v1 behavior
  (test-proven).
- Rollback: `WRITER_REPAIR_POLICY=off` (env, no code redeploy) → v1 path.

## Residual risks (honest)

- R1: tester `remediation.target` misclassification (says scraper, code
  needs rewrite) → writer thrashes in PATCH until the 2-bounce fallback;
  bounded — patch mode costs ≤2 rejected writes over today's path before
  authorizing rewrite, never unbounded thrash.
- R2: patch old_string mismatches amplify `WriterEditFixation` — mitigated
  by pre-seed coming from the same disk bytes + staleness contract; backstop
  unchanged.
- R3: `[REPAIR]` diff on large drafts — difflib on ~180KB files is fast;
  runs once per window exit.
- R4: prod writer-call latency multiplier (OpenRouter from Railway) means
  prod bars may be softer than local; measure before judging.
- R5 (critique M1): mapping-target cycles detour through product_analyzer
  remaps first — the writer-side patch win only lands after remaps exhaust;
  expected and fine, but measured wins will skew toward target=scraper.

## Critique trail

Adversarial fork (2026-11-09) verdict SOUND-WITH-FIXES: 2 refuted claims
(fixed: D1 legacy semantics; fallback per-cycle + mutable cell), 4 breaks
(fixed: B1 nudge/docstring, B2 exclusions named, B3 pin tests listed, B4
tail phrasing), 6 missing (fixed: M1 routing nuance, M2 telemetry plumbing,
M3 test/path corrections, M4 kwarg pop, M5 blast-radius framing, M6 dead
defensive branch noted). All applied.
