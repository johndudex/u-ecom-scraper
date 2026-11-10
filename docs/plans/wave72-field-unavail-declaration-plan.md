# wave-72 — Field-Unavailable Declaration (plan)

Mandate: user decisions 2026-11-10 after prod 1669 (ledger Rows 74-75). Chain: design critique (11 findings, F1 P0) → this plan → adversarial plan critique → TDD → gate → **local e2e** (user-directed).

**User decisions (fixed):**
1. Trigger = BOTH paths: (A) analyzer-evidence contract **always-on**, env `SCRAPER_FIELD_UNAVAIL_EXEMPT` **removed**; (B) empirical declaration when a requested field stays null on every row after honest attempts → declare mid-job, keep extracting the rest.
2. Outcome = **COMPLETED + flag** (no new status). Job carries the unavailable-field list; UI shows it.
3. UI: `/intake/?job=N` panel + `/jobs/` list; **plus fix the deep-link bug** (?job=N shows no asked fields — root-caused: hydrator `intake.html:1933-1937` renders only when `target_fields` non-empty, no else-branch; 4 creation paths persist `[]`; Save on such a panel wipes the list, `views.py:891-894`).
4. D4 `SCRAPER_TERMINAL_PASS_RESCUE`: **keep, stays OFF** (unchanged).

## Driving findings (from adversarial design critique)

- **F1 (P0): D1 is INERT live.** `normalize_fields._merge_fields` (`normalize_fields.py:96-112`) keeps analyzer entries only when `method or selector`; the documented-unavailable entry is anchor-free BY CONTRACT (`route_after_testing.py:165-171`) → dropped from state AND overwritten on disk (`:243-247`) → `_field_documented_unavailable` reads nothing → exemption can never fire in the live graph, env on or off. Wave-71 tests hand-built state, never ran normalize_fields. **The 1669 fix is THIS, not the env removal.** Secondary: writer relay (`subagents.py:545-576`) never tells the writer the field is unattemptable.
- **F2:** "declare after cycle 3" is unreachable — `MAX_TEST_RETRIES = 2` (`constants.py:11`). Per-field cross-cycle evidence needs a declared channel (wave-40: undeclared keys are stripped; `test_wave40_state_channel_contract.py`).
- **F3:** two consumers must not contradict the flag: `_missing_core_stamp` (`tasks.py:416-462`) stamps COMPLETED error_message; partner `sample_persist` (`api/sample_persist.py:61-127`) REFUSES null-core samples. Declaration must name the same columns `null_core_columns` names (`route_after_testing.py:1181-1241`).
- **F4:** always-on removes the kill switch → the notes-only evidence check becomes load-bearing → deterministic tightening required (≥3 probed-sample tokens in notes). Fail-closed stays.
- **F5:** grace not-re-arm (`route_after_testing.py:2188-2206`) must read the DECLARED set too, or a declared field buys one more 4th-window burn.
- **F6:** Path B must be a ROUTE decision, never a writer cycle (repair-policy classification trap). Pattern: grace exempt (`:2195-2206`) — dest unchanged + cascade row.
- **F7:** judge LIVE rows only (`_is_dead_product` → `_drop_example_rows` → `_listing_seed_rows_unexpanded`), use `null_core_columns` (not a bespoke scan), gate on `_scraper_has_real_items` (F15 junk guard); never weaken `_completed_bar_reason`/`_price_wall`.
- **F8:** router returns bare strings (no state update) → declaration must be STAMPED IN A NODE; `_finalize_job` copies state → job row (precedent `state.get("product_count")` `tasks.py:3060`).
- **F9:** tighter Path-B trigger than "exhausted": (verdict PASS **or** ladder exhausted) + column dead per `null_core_columns` + the field's remap fingerprint already in `remediation_fps_seen` — "one honest remap shot", then declare. Handles PASS-at-cycle-2 without burning both windows.
- **F10:** migration = **0055** (`ScrapeJob.fields_unavailable = JSONField(default=list, blank=True)`, precedent `target_fields` `models.py:229`). Consumer sweep done: watchdog (RUNNING-only) / partner status projection / SSE / dedupe / retention / `_promote_scraper` (gates on `pc==0`, unaffected) / pc==0 rescue invariant — all safe; payloads gain the key (`api/readers.py:213,284`).
- **F11:** env blast radius = `route_after_testing.py` only (`:120-130` helper, call sites `:156`,`:192`); `_effective_missing_core` lives at `:184-219` (NOT graph.py). Not in settings.py//health/compose. Rollback after removal = revert commit (supersedes wave-71 plan `:352` rollback claim — historical doc, not edited).

## Design — three commits

### Commit 1 — Path A made REAL and always-on (the actual 1669 fix)
1. **normalize_fields evidence survival**: `_merge_fields` retains anchor-free entries that carry non-empty `notes` (no pin on the current drop; wave-36 seam doc unaffected). The entry survives state AND the on-disk `product_analysis.json`.
2. **Writer relay**: `build_code_writer_message` field-map relay renders documented-unavailable entries as "DOCUMENTED UNAVAILABLE — do not attempt; extract remaining fields" (kills the writer-side chase early).
3. **Always-on swap**: delete `_field_unavail_exempt_enabled` + 2 call sites; env var gone. Unset == fires; `"0"` must NOT disable (proves no stale switch).
4. **F4 tightening** (load-bearing now): `_field_documented_unavailable` requires ≥3 distinct URL/path-like sample tokens in the notes (deterministic, fail-closed). Anchor / resolved_value / live-verdict / `tested:false` disqualifiers + fail-closed on undocumented dead columns: **unchanged** (pinned).
5. **Grace**: D1-grace not-re-arm unchanged (already reads the helper; now it actually fires live).
6. Pin updates (same commit, exact list in TDD section).

### Commit 2 — Path B empirical declaration + COMPLETED+flag persistence
1. **Declaration computation** in `_invoke_code_tester` (NODE, after the test report lands — F8): for each core column dead per `null_core_columns` on live rows (F7 filters), if that field's remap fingerprint ∈ `remediation_fps_seen` and verdict PASS-or-exhausted (F9) → append to state `fields_unavailable` + SessionLog row `field-declared-unavailable`.
2. **ScrapeState channel**: `fields_unavailable: list` declared in state.py + wave-40 CHANNELS.
3. **Router consumes the union**: effective exempt set = analyzer-documented (Path A) ∪ declared (Path B) → missing_core downgrade, PASS arm can ship, grace not-re-arm extends to declared (F5), all as ROUTE decisions (F6).
4. **Persistence**: `_finalize_job` copies `state["fields_unavailable"]` → `ScrapeJob.fields_unavailable` (migration **0055**).
5. **Consumers**: `_missing_core_stamp` unchanged (stamp describes shipped bytes; declaration describes contract — both visible, honest); partner `sample_persist._null_core_fields` **exempts declared columns** (policy adopted per mandate: the job completes; the partner payload carries `fields_unavailable`); `api/readers.py` payload gains the key.
6. Never weakens `_completed_bar_reason` / `_price_wall` / `prune_empty_records` (F7).

### Commit 3 — UI/API truth (the ?job=N fix + badges)
1. `job_api` (`views.py:1400`): `target_fields` empty → `resolved_fields` fallback chain: `field_mapping["resolved_fields"]` → Site schema → content-type core fields (retroactive, no migration).
2. `intake.html` hydrator else-branch (`:1934-1937`): render fallback chips or muted "No fields recorded" — never silent.
3. **n/a badges**: `renderFieldsAll` chip markup (`:946-953`) gains a badge when field ∈ `fields_unavailable` (new `job_api` key); containers `#cfg-chips` + `#chips`.
4. **Save-wipe guard**: `views.py:891-894` mirrors `job_restart`'s empty-posted-value fallback (`:747-751`).
5. `/jobs/` list: `intake_jobs` payload + `job_list.html` badge (after platform span `:58` / badge cluster `:71`); intake library Fields column after Status (payload already carries target_fields).

## TDD suite (RED first; SAME-COMMIT pin rule)

**Commit 1:**
- `tests/test_wave71_field_unavail_exempt.py`: invert `test_env_unset_is_byte_identical_router` (unset now FIRES); delete/invert `test_env_off_disables`, `test_kill_switch_restores_today_route`, `test_exhausted_partial_veto_holds_without_exemption`; NEW `test_env_zero_does_not_disable`; remove `TestSourcePins` helper assertion (`:345-353`); docstring contract lines (`:17-31`).
- NEW `tests/test_wave72_normalize_evidence.py` (the F1 RED): anchor-free documented entry in `product_analysis.json` → run `normalize_fields` → entry survives state + disk + `_field_documented_unavailable` True on returned state. Also: writer relay source pin (DOCUMENTED UNAVAILABLE section).
- `tests/test_wave55_router_truth_gates.py` `TestFieldUnavailExemptDoesNotFire`: invert `test_env_unset_keeps_m1_byte_identical`; setenv lines become no-ops; docstring update.
- `tests/test_wave22_remediation_grace.py` `TestGraceFieldUnavailExempt`: invert `test_env_unset_keeps_grace_byte_identical`; ENV attr/setenv no-op cleanup.
- `tests/test_wave71_terminal_pass_rescue.py`: delenv/setenv no-ops; re-comment D1-composition tests.
- `tests/test_f15_ground_truth.py`: comment-only pin update (`:195-197`).

**Commit 2:**
- `tests/test_wave40_state_channel_contract.py`: add `fields_unavailable` to CHANNELS (`:33-46`).
- NEW `tests/test_wave72_field_unavail_declared.py`: route ships on declared (exhausted + dead column + remap-fp seen → field_confirmation + cascade row); F9 ordering RED (PASS + remap-already-attempted declares without waiting); fail-closed (junk rows `_scraper_has_real_items` fails → no declaration); grace not-re-arm for declared; no writer cycle with declared remediation; `_finalize_job` copies to job row (migration 0055 round-trip).
- `tests/test_wave55_finalize_gates.py`: MISSING-CORE stamp × declared-field policy pin (stamp still fires).
- Partner persist pin: declared column exempt from `_null_core_fields` refusal; undeclared null core still refuses.
- `tests/test_wave71_field_unavail_exempt.py` F4 pins: <3 sample tokens → not exempt (fail-closed); 3 tokens → exempt.

**Commit 3:**
- Views tests: `job_api` resolved-fallback chain (4 precedence cases) + `fields_unavailable` key; `intake_jobs` payload key; Save-wipe guard (empty post keeps prior fields).
- Template pins: else-branch + n/a badge markup in `renderFieldsAll`; `job_list.html` badge.

## Local e2e (user-directed)
1. Full gate `tests/ webapp/` + ruff after each commit.
2. **Live local run: truesociety `search_term` "bridal dress"** (1669 shape) on the local stack: expect analyzer documents no-price → normalize RETAINS → writer told → tester PASS → Path A ships at cycle 1 → field_confirmation (skip_approvals) → execution → **COMPLETED** (not FAILED) with rows, `fields_unavailable=["price"]` on the job row, zero price-chase cycles.
3. **UI browser-verify** (standing rule): `/intake/?job={id}` full-page + chips close-up 2× + computed-style asserts on the n/a badge + resolved-fallback chips visible; `/jobs/` card badge visible.
4. Unit-level Path B coverage via the RED suite (analyzer-missed case needs fixture, not live).

## Rollback
No env switch survives (user mandate). Rollback = `git revert` per commit — **dependency order: 2 depends on 1; commit 3 depends on 2 for the n/a badge (reverting 2 under 3 breaks the badge); commit 3's deep-link items (job_api fallback, hydrator else-branch, Save guard) are independent of 2**. Wave-71 plan `:352` rollback claim superseded — historical doc untouched.

## Adopted amendments (plan critique 2026-11-10, verdict SOUND-WITH-FIXES)

**P0-1 — the F1 fix is self-defeating without the verification-pass repair.** `normalize_fields` hands merged fields to `_verify_mappings` then saves; `src/field_verification.py:330-346` stamps `info["tested"]`/`info["render_provenance"]` UNCONDITIONALLY — an anchor-free entry gets `tested="skipped"` (`_RENDERABLE_METHODS` excludes `not_available`), and `_field_documented_unavailable` treats `tested=="skipped"` as a live verdict that disqualifies (`route_after_testing.py:177-178`). On-disk proof: `workspace/truesociety-com/product_analysis.json` price entry already carries `{"method": "not_available", "tested": "skipped", "render_provenance": "full"}`. Commit 1 therefore ALSO:
  (a) `field_verification.verify_field_mappings`: skip anchor-free entries (no selector/api_path/api_fallback_path/jsonld_key/attribute) — stamp nothing;
  (b) `_field_documented_unavailable`: `tested=="skipped"` on an ANCHOR-FREE entry = no-verdict (heals poisoned prod artifacts on resume; "verified"/"empty" stay disqualifying);
  (c) the F1 RED test runs the FULL CHAIN: anchor-free documented entry on disk → `normalize_fields` (merge + verify + save) → reload → `_field_documented_unavailable` True. NOT a `_merge_fields` unit test.

**P0-2 — F4 predicate replaced** (URL-token floor rejects the real analyzer vocabulary: truesociety notes name style codes "sy8407, ml2010, …", not URLs; the contract `.opencode/agents/product-analyzer.md:120-137` prescribes codes). Exact deterministic predicate, BOTH required:
  (i) probe-quantifier anchor: case-insensitive `\b(checked|probed|sampled|verified|examined)\b[^.\n]{0,80}?\b(\d+|three|four|five|six)\b`;
  (ii) ≥3 DISTINCT identifier tokens: split notes on `[,;]`, count segments containing `[A-Za-z0-9][A-Za-z0-9_.-]{3,}`.
  Second evidence source accepted: `analysis["not_available_fields"][field]["evidence"]` (present in real artifacts, not in the .md contract) satisfies the same predicate.

**P1-3 — F9 trigger made evaluable.** `_remediation_fingerprint` returns "" for PASS reports and hashes can't map back to fields. Adopt option (i): the writer node also appends a structured ledger `remediation_fields_seen: list[str]` (graph.py `:9192-9202` site) alongside the hashes; Path B tests `field ∈ remediation_fields_seen`. New state channel.

**P1-4 — declaration-time job-row stamp.** `finalize_from_artifacts` (`tasks.py:1041`) completes jobs with NO graph state (worker death, soft time-limit) — a `_finalize_job`-only copy leaves the flag empty exactly on long chase-then-declare jobs. Stamp `ScrapeJob.fields_unavailable` IN THE TESTER NODE at declaration time (ORM precedent: partner-sample hook `graph.py:12253-12263`); keep the `_finalize_job` copy as belt-and-braces. RED test: declaration → forced `finalize_from_artifacts` → job row carries the list.

**P1-5 — junk guard replaced.** `_scraper_has_real_items` requires title + ≥1 of the output fields (price/availability for products) — circular on the flagship class (null price AND null availability ⇒ no row passes ⇒ Path B can never declare). Gate instead on: `_artifact_core_coverage` readable=True with ≥ min_count live rows (`_is_dead_product`-filtered; 1 for url_list/list_page, 3 otherwise).

**P2 adoptions:** stamp computed at the tester node's single `return update` exit (~`:12754`, post verdict-mutation — auth-wall/force-FAIL/L2 arms run first; premature stamping would read a verdict the router never sees); partner persist hook runs BEFORE the declaration (first-PASS job still refuses its sample — today's behavior, stated; exempt path adds ≥1 non-null non-declared core safeguard so an all-declared sample can't ship); `fields_unavailable` + `remediation_fields_seen` declared `Annotated[list, _last_write_wins]` with read-modify-write in the node (operator.add forbidden by wave-40 pin); commit-1 pin list gains `tests/test_field_map_summarizer.py` (DOCUMENTED UNAVAILABLE marker takes precedence over the honesty/guess branch `subagents.py:601-610`; no verbatim notes for non-API fields — pins `:201`, `:309-328`); exhausted declared runs may reach execution DIRECTLY via the W26-3 conditional edge (`graph.py:14087`) without field_confirmation — cascade wording + e2e expectation allow both; UX note: under skip_approvals=False these jobs now land in field_confirmation's sample prompt (new prompt, accepted); Save-wipe mirror semantics stated (explicit clear-all not possible via job_update — accepted; posting target_fields clears field_mapping per F3 `:895-899`); e2e wipes `workspace/truesociety-com/` for a fresh 1669 shape (artifact healing itself is covered by the full-chain RED test, not the live run).
