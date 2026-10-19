# W1 — execute-after-FAIL seam (job 690 residual): RCA + plan

Branch: wave-42e-antibot-section · READ-ONLY analysis; only this file written.
Mandate: user authorized fixing the "tester-failed draft can still EXECUTE with no
evidence gate" seam; HARD CONSTRAINT: no new langgraph interrupt().

---

## 1. RCA chain with anchors

Job 690 (golde-co, list_page, force_full regen) + job 680 (nordstrom-com, list_page) —
the only two fires of this arm in fleet history (SessionLog
`content__icontains='mapping-remap-denied'` → exactly 2 rows: job 680 seq 254, job 690
seq 139; zero fires in prod traffic — both are local e2e jobs).

1. `code_tester` writes a FAIL verdict — 690: `Assessment: FAIL, confidence 0.85,
   Issues: 4 (3 high), ready_for_execution=false`, remediation
   `{target: "mapping", fields: ["price","currency","availability"]}`
   (SessionLog 690 seq 137; report at `workspace/{slug}/test_report.json`).
2. `route_after_testing` (webapp/agents/nodes/route_after_testing.py) — the denial arm
   **:3208-3223** sits INSIDE the `retry_count < MAX_TEST_RETRIES` ladder (**:3196**),
   i.e. it fires on the FIRST FAIL with zero fix attempts consumed. When
   `remediation.target == "mapping"` and `_remap_proven_dead(state, fields)`
   (**:72-97**; requires every named field `tested=="empty"` AND
   `render_provenance=="full"` in `state["content_analysis"]|["product_analysis"].fields`)
   → `_log_cascade(state, "mapping-remap-denied", …)` (**:3219-3222**, row via
   `_log_cascade` **:1644-1675** → `graph._log_event_row`) and
   `return "field_confirmation"` (**:3223**).
3. `field_confirmation` (webapp/agents/nodes/field_confirmation.py) — the execute-anyway
   path starts at **two auto-execute arms**, neither of which reads the tester verdict:
   - **:377-379** `skip_approvals` (intake jobs) → `Command(goto="run_execution")` —
     **the 690 seam**;
   - :258-275 `sample_only` (playground/debug) → same goto.
   The attended path (:385-423) interrupts and is NOT touched by this plan.
4. `run_execution` — 690 executed the known-failed draft in ~4 min
   (Step rows: execution 23:55:01 → 23:59:07), produced 30 title-only rows; every
   run_execution junk bar passed (rows are real rows with titles/URLs) →
   `execution_status="SUCCESS"` (run_execution.py:2344-2350).
5. Damage containment as shipped TODAY (0e6d6c8): finalize recorded pc=0
   (`_override_count_items` → `has_substantive_field` — title is bookkeeping,
   src/content_types.py:520-537 + `_ALWAYS_PRESENT_FIELDS`), job 690 is
   `status=completed, product_count=0` with `[MISSING-CORE …]` disclosure in
   error_message (DB-verified), and `cleanup`'s promotion held:
   `graph._promotion_item_count` (graph.py:1928-1964) → 0 substantive → job-77 guard
   `_promote_scraper` (graph.py:2006-2011) did NOT promote — the good prod scraper
   survived.

**State keys carrying the tester verdict into the seam** (what any gate would read):
`state["test_report"]` (overall_assessment, confidence_score, issues[].severity,
remediation{target,fields}) · `state["test_retry_count"]`, `state["remap_count"]` ·
`state["skip_approvals"]`, `state["sample_only"]`, `state["job_id"]` ·
`state["content_analysis"]|["product_analysis"].fields[name].{tested,render_provenance}`
(inputs of `_remap_proven_dead`). **The denial itself is NOT in state** — it exists only
as a SessionLog row (agent=`route_after_testing`, content contains
`action=mapping-remap-denied`). Any stateless check must RE-DERIVE it
(`route_after_testing._remap_proven_dead(state, report.remediation.fields)`).

---

## 2. The honest question — gate or telemetry? ANSWER: telemetry-only. The evidence

**No available pre-execution signal separates the pass from the junk.** The two fires
had near-identical tester shapes:

| | 680 nordstrom | 690 golde |
|---|---|---|
| tester verdict | FAIL, conf 0.8, issues 3 (1 high), ready=false | FAIL, conf 0.85, issues 4 (3 high), ready=false |
| remediation | mapping, `['price']` | mapping, `['price','currency','availability']` |
| outcome of the execute-anyway run | **completed, pc=6 substantive, price 3/6 (OOS truth, PRICE-GATE-disclosed) — a real PASS** | completed, pc=0, 30 title-only junk rows |

A deny/cleanup gate keyed on the tester verdict (or on "remap_denied re-derived true")
would have **flipped 680 — a legitimate pass — into an honest FAIL**. That is not
hypothetical: it is 1 of the only 2 observations. Observed false-veto rate of any
pre-execution gate on this class: 50% (n=2). It fails the standing objective (pass rate
first; "a gate veto on a site that extracted good rows is a missed pass"). The
mechanistic reason: **execution is not a replay of the failed test — it is the
strongest run of the job** (full discovery at scale, residential ladder, longer
timeouts), which is exactly why 680's "proven-dead" price mapping worked at execution.

Class rarity: the arm shipped wave-32 (~Sept 21). Zero prod fires across the retry-42
campaign (102 jobs) and the prod 85%-pass week; both fires are local e2e sites (hard
walls chosen for e2e). Residual damage per fire after 0e6d6c8: ~4 min of execution +
a completed-pc=0 job that already discloses MISSING-CORE + no promotion. The
catastrophic mode (clobber) is fixed and tested (test_wave68_690_rca_fixes.py
TestPromotionItemCount, 6 tests + end-to-end).

The genuinely fresh-evidence option (require a remediated re-verify or a materially
different draft) is incoherent here: the denial arm exists precisely because remapping
is PROVEN futile (wave-32 provenance guard, sharpened by 0e6d6c8's skipped-vs-empty
fix). Demanding fresh evidence = demanding a fix cycle we can prove cannot help.

**RECOMMENDATION: telemetry-only landing.** One loud SessionLog row naming the moment a
known-failed draft is auto-executed, so the class becomes countable fleet-wide and the
next RCA needs no archaeology. No routing change. Revisit a gate ONLY if the telemetry
shows the class growing AND a pc>0 junk shape appearing (i.e. finalize's ground truth
and the row disagree).

---

## 3. The fix (minimal)

**New helper + one call site in `webapp/agents/nodes/field_confirmation.py`. No other
file changes.**

1. `_execute_after_fail_row(state: ScrapeState) -> str | None` — returns the marker row
   content or None:
   - None when `state.get("test_report")` is not a dict, or
     `overall_assessment == "PASS"`, or verdict missing (UNKNOWN → treat as None? NO —
     fire on any non-PASS verdict incl. UNKNOWN; a missing verdict with a report on
     disk is suspicious, but keep it simple: fire unless assessment == "PASS").
   - Otherwise builds (mirroring `_log_cascade`'s single-line, grep-friendly format):
     `[EXECUTE-AFTER-FAIL] verdict={assessment} high={n_high} issues={n_issues}
     confidence={conf:.2f} retry={test_retry_count}/{MAX_TEST_RETRIES}
     remap_denied={bool} fields={remediation.fields or []}`
     where `remap_denied` is re-derived: `remediation.get("target")=="mapping"` and
     `route_after_testing._remap_proven_dead(state, remediation.fields)` — lazy import
     inside the function (nodes/graph circularity; same pattern as `_log_cascade`:1657).
     Every read wrapped in try/except → on ANY surprise return a degraded but truthful
     row (`remap_denied=unknown`) or None only if the report itself is unreadable.
2. Call site — the `skip_approvals` arm, **before** `return Command(goto="run_execution")`
   (:377-379): persist via `graph._log_event_row(state.get("job_id"), "field_confirmation",
   row)` with the same best-effort try/except contract as `_persist_field_confirmation_*`
   (a telemetry failure must never change routing). agent=`field_confirmation` so
   `SessionLog.objects.filter(agent="field_confirmation",
   content__icontains="EXECUTE-AFTER-FAIL")` is the class query.
3. Optional (same one line, mark clearly in review): the `sample_only` arm (:258-275)
   gets the same call — instruments playground runs; zero routing effect. If time-boxed,
   skip; the incident class is the skip_approvals arm.

That is the whole change: +1 helper, +1 (or +2) call lines, 0 routing edits.

---

## 4. MUST-NOTs

1. **MUST NOT introduce any new `interrupt()`** or change the attended field_confirmation
   path (:385-463) in any way — byte-identical behavior when `skip_approvals` is falsy.
2. **MUST NOT change the denial arm's routing** (route_after_testing.py:3208-3223 stays
   `return "field_confirmation"`). A `cleanup` deny here would have failed job 680's
   real pass (§2). tests/test_wave32_remap_denial.py's 4 asserts must pass untouched.
3. **MUST NOT touch the 0e6d6c8 fixes**: `src/field_verification.py` prose→skipped
   semantics, `graph._promotion_item_count`, `_writer_window_ended_without_final_answer`,
   and tests/test_wave68_690_rca_fixes.py stays green unmodified.
4. **MUST NOT weaken `_remap_proven_dead`** or the wave-32 provenance guard, and MUST
   NOT disturb the wave-57/58 remediation arms that DO carry evidence
   (`_remediation_grace`/`_terminal_after_retest_check` :1909-2038,
   `_remediation_fingerprint` dedupe, the live remap arm :3224-3242, the
   `confident-fail-veto`/ground-truth arms).
5. **MUST NOT add state-schema keys or change run_execution's junk bars / finalize /
   job-status semantics** (no completed→failed conversion; the uniform-price-wall
   carve-out in scraper/tasks.py depends on MISSING-CORE staying a disclosure, not a
   verdict).
6. **MUST NOT let telemetry failures affect the graph**: every new call best-effort,
   exceptions swallowed + `logger.warning`, exactly like `_persist_field_confirmation_*`
   (field_confirmation.py:535-554).
7. Lint gate scope is `webapp/ src/` only (ruff); keep the test file clean anyway.

---

## 5. TDD matrix (red first) — `tests/test_w6h_w1_execute_gate.py` (new file)

Follow the established pattern: pure-function asserts + `inspect.getsource` wiring pins
(model: tests/test_wave68_690_rca_fixes.py:246-302 TestWindowEndTelemetry; django setup
boilerplate copied from tests/test_wave32_remap_denial.py:16-34).

Red (write first, watch them fail):
- R1 `row_fires_on_690_shape` — state with test_report FAIL/3-high/remediation
  mapping `['price','currency','availability']` + content_analysis fields proven dead →
  row contains `[EXECUTE-AFTER-FAIL]`, `verdict=FAIL`, `high=3`,
  `remap_denied=true`, the field list.
- R2 `row_re derives_denial_without_state_marker` — same shape but WITHOUT any denial
  marker in state (the real condition; proves re-derivation path).
- R3 `silent_on_clean_pass` — test_report PASS (clean-PASS arm shape, retry <
  MAX) → None (hot path must stay noise-free).
- R4 `silent_without_report` — no test_report → None.
- R5 `degraded_not_crashing` — remediation fields not in content_analysis /
  malformed report → returns a row or None, never raises.
- R6 `skip_approvals_arm_wires_the_row` — `inspect.getsource(field_confirmation)`:
  `_execute_after_fail_row` called inside/below the `skip_approvals` branch and before
  its `goto="run_execution"`; `_log_event_row` present (SessionLog row, not logger
  only — the reason this shape stayed invisible through 690's RCA).
- R7 `attended_path_untouched` — source pin: the helper call does NOT appear in the
  interrupt/approve/reject section (guards MUST-NOT 1).
- R8 `denial_arm_routing_unchanged` — rerun the 4 test_wave32_remap_denial.py asserts
  verbatim as a non-regression pin (or import+run that module's tests in CI as today;
  assert `route_after_testing(st) == "field_confirmation"` on the denial shape with
  skip_approvals=True).

Green expectations: G1-G8 mirror R1-R8 after the field_confirmation.py change. Full
gate expectation: `docker compose exec django pytest webapp/ tests/` — baseline
5,581 passed + new file; residue (2 job80 + 11 wave52) must stay baseline-identical;
ruff clean on webapp/ src/.

## 6. Behavior-change pins (the complete list)

- P1 skip_approvals arrival with a non-PASS test_report → ONE extra SessionLog row
  (agent=field_confirmation). No state change, no routing change, no timing change.
- P2 PASS-verdict arrival → zero new rows (R3).
- P3 Attended mode → bit-identical (R7 + manual: no diff in the interrupt payload).
- P4 route_after_testing → no diff at all.
- P5 sample_only arm (if included) → one extra row in playground runs only.

## 7. e2e bar (≤2 concurrent, LOCAL JOBS CAP respected)

One job, fired only after the certifying suite is edited+green (suite rule):
re-drive **golde.co** (force_full, the 690 shape) as an intake job.
PASS criteria:
1. SessionLog contains the `[EXECUTE-AFTER-FAIL]` row naming verdict/high-issues/
   `remap_denied=true`/fields;
2. job completes with pc=0 and MISSING-CORE disclosure (unchanged from 690);
3. `scrapers/golde-co/scraper.py` SHA **unchanged** pre→post (promotion still held);
4. zero new interrupts; job reaches terminal without pausing.
If golde.co is unreachable, any intake site whose draft FAILs 3-high and still
auto-executes satisfies the bar — criteria 1/3/4 are the load-bearing ones.

**[w6h W1 plan-gate revision (a) — not-live-triggerable outcome]** If the golde
e2e re-drive PASSES without ever reaching the arm (the 692 outcome — zero
``mapping-remap-denied`` rows, hence zero ``[EXECUTE-AFTER-FAIL]`` rows), the
R1-R8 behavioral matrix in ``tests/test_w6h_w1_execute_gate.py`` IS the arm's
evidence and the arm is recorded NOT-LIVE-TRIGGERABLE. Do not force a killed
shape to fire just to see the row live (same record that closed the wave-68
retry-overrides docstring question).
Telemetry-only means NO further e2e matrix; the 690 containment layer already has its
own live proof (job 690 post-fix promotion held).

## 8. If telemetry later justifies a gate (sketch, NOT authorized now)

The gate would live in the skip_approvals arm, re-derive via
`_remap_proven_dead` + require ALL of: denial re-derived true AND every CORE field of
the content type in remediation.fields AND finalize-grade substantive-0 in the tester's
own output — i.e. deny only the 690 shape, never the 680 shape (`['price']`-only).
Do not build this on today's evidence: n=2, one of which a gate would have wrongly
vetoed.
