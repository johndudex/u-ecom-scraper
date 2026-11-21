"""[wave-72 commit 2] Path-B empirical field-unavailable declaration.

The analyzer-evidence contract (commit 1) covers the case the analyzer
PROVED before mapping. This commit adds the EMPIRICAL twin: a core column
that stays dead on every live row even after an honest remap attempt is
declared unavailable MID-JOB (in the tester node — routers return bare
strings and cannot write state), the job keeps extracting the rest, and
the router consumes the union (analyzer-documented ∪ declared) so the
verdict can ship as COMPLETED + flag instead of dying in the chase ladder
(1637/1669: 185 writer calls, ~9.6M tokens, 0 rows).

Contract:
- declaration trigger (F9): (PASS verdict OR ladder exhausted) + core
  column dead per ``null_core_columns`` on live rows + the field already
  targeted by a structural remediation (``remediation_fields_seen`` —
  "one honest remap shot") + live-row floor (P1-5: 1 for url_list/
  list_page, 3 otherwise — the junk guard must not declare on scrap);
- the writer node ledgers every remediation's target fields (the
  fingerprint list's field-axis twin — fingerprints cannot map back to
  fields, P1-3);
- declaration-time ORM stamp on the job row (P1-4: finalize_from_artifacts
  completes jobs with NO graph state — a finalize-only copy leaves the
  flag empty exactly on long chase-then-declare jobs); _finalize_job copy
  stays as belt-and-braces;
- router consumes the UNION: effective exempt set = analyzer-documented ∪
  declared (fail-closed holds — one undocumented dead column still gates);
- grace not-re-arm extends to declared (F5: a declared field must not buy
  one more 4th-window burn);
- partner persist exempts declared columns (policy: the job completes,
  the payload carries fields_unavailable) with the ≥1 non-null
  non-declared core safeguard (an all-declared sample is not a sample);
- channels declared per the wave-56b/wave-40 rule (undeclared keys are
  silently stripped from a node's update).

Run: docker compose exec -T django bash -lc "cd /app && PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave72_field_unavail_declared.py -q"
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import contextlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

rat = importlib.import_module("agents.nodes.route_after_testing")  # noqa: E402


@contextlib.contextmanager
def mock_project_root(tmp_path):
    old = os.environ.get("PROJECT_ROOT")
    os.environ["PROJECT_ROOT"] = str(tmp_path)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("PROJECT_ROOT", None)
        else:
            os.environ["PROJECT_ROOT"] = old


def _stage_output(tmp_path, slug, rows, name="output_sample.json"):
    ws = tmp_path / "workspace" / slug
    ws.mkdir(parents=True, exist_ok=True)
    (ws / name).write_text(
        json.dumps({"metadata": {}, "products": rows}), encoding="utf-8"
    )
    return ws / name


def _pass_report(**over):
    rep = {
        "overall_assessment": "PASS",
        "confidence_score": 0.95,
        "ready_for_execution": True,
        "issues": [],
        "results": {"successful_extractions": 4},
        "phases_tested": {"phase1_discovery": True, "phase2_extraction": True},
    }
    rep.update(over)
    return rep


def _rows(n=4):
    return [
        {"title": f"Bridal Look {i}", "price": None, "availability": "in stock",
         "currency": "USD",
         "url": f"https://truesociety.com/products/look-{i}",
         "src_url": "https://truesociety.com/collections/bridal"}
        for i in range(1, n + 1)
    ]


def _state(tmp_path=None, rows=None, report=None, declared=None,
           remediation_fields=None, **over):
    state = {
        "job_id": 0,
        "site_slug": "truesociety-com",
        "page_type": "product",
        "content_type_config": {"content_type": "product",
                                "output_key": "products"},
        "input_mode": "search_term",
        "test_report": report if report is not None else _pass_report(),
        # Path-B-only shape: NO analyzer evidence for price (the analyzer
        # MISSED the wall — that is what Path B exists for).
        "content_analysis": {"fields": {}},
        "skip_approvals": True,
        "test_retry_count": 0,
        "forced_retest_count": 0,
        "remediation_fields_seen": list(remediation_fields or []),
        "fields_unavailable": list(declared or []),
    }
    if tmp_path is not None:
        _stage_output(tmp_path, "truesociety-com", rows if rows is not None else _rows())
    state.update(over)
    return state


# ── the declaration helper ──────────────────────────────────────────────────


class TestDeclarationTrigger:
    """``_declare_unavailable_fields`` — F9 trigger + P1-5 floor, fail-closed."""

    def test_exhausted_plus_remap_attempt_declares(self, tmp_path):
        update: dict = {}
        st = _state(tmp_path, report=_pass_report(),
                    remediation_fields=["price"])
        st["test_retry_count"] = rat.MAX_TEST_RETRIES
        with mock_project_root(tmp_path):
            newly = rat._declare_unavailable_fields(st, update)
        assert newly == ["price"]
        assert update["fields_unavailable"] == ["price"]

    def test_pass_verdict_plus_remap_attempt_declares_without_exhaustion(
        self, tmp_path
    ):
        """F9 ordering: a PASS with the remap already attempted declares
        NOW — no second window burned waiting for exhaustion."""
        update: dict = {}
        st = _state(tmp_path, report=_pass_report(),
                    remediation_fields=["price"])
        st["test_retry_count"] = 0
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == ["price"]

    def test_no_remap_attempt_fails_closed(self, tmp_path):
        """Without the "one honest remap shot" evidence, a dead column may
        still be a fixable mapping bug — no declaration."""
        update: dict = {}
        st = _state(tmp_path, report=_pass_report(), remediation_fields=[])
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == []
        assert "fields_unavailable" not in update

    def test_fail_verdict_without_exhaustion_does_not_declare(self, tmp_path):
        update: dict = {}
        st = _state(tmp_path, report=_pass_report(overall_assessment="FAIL",
                                                  ready_for_execution=False),
                    remediation_fields=["price"])
        st["test_retry_count"] = 0
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == []

    def test_junk_rows_below_floor_do_not_declare(self, tmp_path):
        """P1-5: 2 live rows on a non-list mode (floor 3) is scrap — the
        junk guard must not declare on it."""
        update: dict = {}
        st = _state(tmp_path, rows=_rows(2),
                    report=_pass_report(), remediation_fields=["price"])
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == []

    def test_dead_report_does_not_declare(self, tmp_path):
        """The dead-tester arm ships test_report=None — no verdict the
        router will see, no declaration. (Set explicitly: the _state
        fixture treats report=None as its PASS default.)"""
        update: dict = {}
        st = _state(tmp_path, remediation_fields=["price"])
        st["test_report"] = None
        st["test_retry_count"] = rat.MAX_TEST_RETRIES
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == []

    def test_no_dead_column_does_not_declare(self, tmp_path):
        rows = [
            {"title": f"Look {i}", "price": "$10.00",
             "availability": "in stock", "currency": "USD",
             "url": f"https://truesociety.com/products/look-{i}",
             "src_url": "https://truesociety.com/collections/bridal"}
            for i in range(1, 5)
        ]
        update: dict = {}
        st = _state(tmp_path, rows=rows, report=_pass_report(),
                    remediation_fields=["price"])
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == []

    def test_pass_selectivity_declares_only_evidenced_dead_columns(self, tmp_path):
        """[wave-72 e2e #3] Per-field evidence selectivity lives on the
        PASS-BEFORE-EXHAUSTION window: two dead columns, one remap-attempted
        → declare just that one (the other stays veto-driving; fail-closed
        at the router). At exhaustion BOTH declare — see
        test_exhausted_declares_all_dead_columns_without_evidence."""
        rows = [
            {"title": f"Look {i}", "price": None, "availability": None,
             "currency": "USD",
             "url": f"https://truesociety.com/products/look-{i}",
             "src_url": "https://truesociety.com/collections/bridal"}
            for i in range(1, 5)
        ]
        update: dict = {}
        st = _state(tmp_path, rows=rows, report=_pass_report(),
                    remediation_fields=["price"])
        st["test_retry_count"] = 0
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == ["price"]

    def test_dedupes_against_existing_declaration(self, tmp_path):
        update: dict = {}
        st = _state(tmp_path, report=_pass_report(),
                    remediation_fields=["price"], declared=["price"])
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == []

    def test_exhausted_declares_all_dead_columns_without_evidence(self, tmp_path):
        """[wave-72 e2e #3 RED, local 723] At EXHAUSTION the mandate's own
        trigger is EMPIRICAL: "if the field is really not available in any
        of the sample even after cycle 3" — every remap window is spent, so
        any core column still dead on every live row IS unavailable. The
        evidence filter (attempted/documentd) applies only to the earlier
        PASS windows: 723 died because its analyzer wrote floor-passing
        notes for currency but NOT availability (722's run was the exact
        reverse — the vocabulary is stochastic), leaving availability
        outside the union → severity force → exhausted-FAIL on a PASS."""
        rows = [
            {"title": f"Look {i}", "price": None, "availability": None,
             "currency": "USD",
             "url": f"https://truesociety.com/products/look-{i}",
             "src_url": "https://truesociety.com/collections/bridal"}
            for i in range(1, 5)
        ]
        update: dict = {}
        st = _state(tmp_path, rows=rows, report=_pass_report(),
                    remediation_fields=[])
        st["test_retry_count"] = rat.MAX_TEST_RETRIES
        with mock_project_root(tmp_path):
            newly = rat._declare_unavailable_fields(st, update)
        assert sorted(newly) == ["availability", "price"]
        assert sorted(update["fields_unavailable"]) == [
            "availability", "price"
        ]

    def test_pass_before_exhaustion_still_requires_evidence(self, tmp_path):
        """The evidence filter SURVIVES on the mid-ladder PASS windows — a
        fixable mapping bug (no honest remap shot yet, no analyzer proof)
        must not declare there (the original P1-3 rationale)."""
        rows = [
            {"title": f"Look {i}", "price": None, "availability": None,
             "currency": "USD",
             "url": f"https://truesociety.com/products/look-{i}",
             "src_url": "https://truesociety.com/collections/bridal"}
            for i in range(1, 5)
        ]
        update: dict = {}
        st = _state(tmp_path, rows=rows, report=_pass_report(),
                    remediation_fields=["price"])
        st["test_retry_count"] = 0
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == ["price"]

    def test_documented_evidence_declares_without_remap(self, tmp_path):
        """[wave-72 Path A RED] The analyzer PROVED the field unavailable
        (commit-1 evidence contract, passes the floor) — the flagship
        first-PASS ship must still carry the flag WITHOUT a writer remap
        attempt (local 721: price/availability/currency null on 5/5 rows
        under a PASS verdict would otherwise complete with an EMPTY flag,
        violating the mandate)."""
        update: dict = {}
        st = _state(tmp_path, report=_pass_report(), remediation_fields=[])
        st["content_analysis"]["fields"]["price"] = {
            "method": "none",
            "selector": None,
            "tested": True,
            "available": False,
            "notes": (
                "NOT AVAILABLE - do not attempt extraction. Evidence (>=3 "
                "samples per NOT-available rule): ml2010, winona, sy8407 "
                "PDPs plus the 906-card /wedding-dresses/ listing - zero "
                "price elements, zero currency+digit matches in body text "
                "on all four."
            ),
        }
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == ["price"]
        assert update["fields_unavailable"] == ["price"]


# ── the router consumes the union ───────────────────────────────────────────


class TestRouterConsumesUnion:
    """Effective exempt set = analyzer-documented ∪ declared."""

    def test_declared_only_shape_ships_on_exhausted(self, tmp_path):
        """The Path-B-only integration: NO analyzer evidence, the field is
        declared mid-job, PASS 0.7 at exhaustion → field_confirmation
        (today: the veto kills the run and it cleans up 0 rows)."""
        # [wave-74 C1 fixture modernization] the production shape is a
        # two-phase search_term run that extracted 4 live rows — it
        # necessarily walked phase 1 with yield, and code_tester copies the
        # run's metadata.discovery_coverage into the report. The shared
        # _pass_report predates that artifact; THIS test's report carries it
        # (narrowest blast radius: the fail-closed sibling keeps its stale
        # fixture deliberately). Assertions byte-identical.
        st = _state(
            tmp_path,
            report=_pass_report(
                confidence_score=0.7,
                discovery_coverage={"ran_phase1": True, "found": 4},
            ),
            declared=["price"], remediation_fields=["price"])
        st["test_retry_count"] = rat.MAX_TEST_RETRIES
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) == "field_confirmation"

    def test_effective_missing_core_consumes_union(self, tmp_path):
        st = _state(tmp_path, declared=["price"])
        with mock_project_root(tmp_path):
            raw = rat._core_field_zero_coverage({}, st)
            assert raw == "price"
            assert rat._effective_missing_core(st, raw) is None

    def test_partial_union_still_fails_closed(self, tmp_path):
        """availability ALSO dead but neither documented nor declared → the
        gate keeps the raw value (R1 kill holds for the union too)."""
        rows = [
            {"title": f"Look {i}", "price": None, "availability": None,
             "currency": "USD",
             "url": f"https://truesociety.com/products/look-{i}",
             "src_url": "https://truesociety.com/collections/bridal"}
            for i in range(1, 5)
        ]
        st = _state(tmp_path, rows=rows, declared=["price"])
        with mock_project_root(tmp_path):
            raw = rat._core_field_zero_coverage({}, st)
            assert raw is not None
            assert rat._effective_missing_core(st, raw) == raw

    def test_undeclared_dead_column_still_vetoes(self, tmp_path):
        st = _state(tmp_path, report=_pass_report(confidence_score=0.7),
                    declared=[], remediation_fields=["price"])
        st["test_retry_count"] = rat.MAX_TEST_RETRIES
        with mock_project_root(tmp_path):
            assert rat.route_after_testing(st) != "field_confirmation"


# ── grace not-re-arm extends to declared (F5) ───────────────────────────────


class TestGraceDeclared:
    def test_declared_field_does_not_rearm_grace(self, tmp_path):
        """A remediation targeting a DECLARED field is unattemptable — the
        grace must not re-arm for it (one more 4th-window burn otherwise)."""
        st = _state(declared=["price"])
        st["test_report"] = _pass_report()
        st["test_report"]["remediation"] = {
            "target": "scraper", "field": "price",
            "fix": "extract the price",
        }
        assert rat._terminal_after_grace_check(st, "cleanup") == "cleanup"

    def test_undeclared_field_still_earns_grace(self, tmp_path):
        st = _state(declared=[])
        st["test_report"] = _pass_report()
        st["test_report"]["remediation"] = {
            "target": "scraper", "field": "price",
            "fix": "extract the price",
        }
        assert rat._terminal_after_grace_check(st, "cleanup") == "code_writer"


# ── persistence: job-row stamp, finalize copy, payload ──────────────────────


@pytest.mark.django_db
class TestPersistence:
    def test_declaration_stamps_job_row(self, tmp_path):
        """P1-4 RED: the declaration ORM-stamps ScrapeJob.fields_unavailable
        AT DECLARATION TIME (finalize_from_artifacts completes jobs with no
        graph state — a finalize-only copy misses exactly the long
        chase-then-declare jobs)."""
        from scraper.models import ScrapeJob

        ScrapeJob.objects.create(
            url="https://truesociety.com/", site_folder="truesociety-com"
        )
        job_id = ScrapeJob.objects.latest("id").id
        update: dict = {}
        st = _state(tmp_path, report=_pass_report(),
                    remediation_fields=["price"], job_id=job_id)
        st["test_retry_count"] = rat.MAX_TEST_RETRIES
        with mock_project_root(tmp_path):
            assert rat._declare_unavailable_fields(st, update) == ["price"]
        job = ScrapeJob.objects.get(pk=job_id)
        assert job.fields_unavailable == ["price"]

    def test_model_field_roundtrip(self):
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url="https://truesociety.com/", site_folder="truesociety-com",
            fields_unavailable=["price", "availability"],
        )
        job.refresh_from_db()
        assert job.fields_unavailable == ["price", "availability"]

    def test_status_payload_carries_key(self):
        """api/readers payloads gain fields_unavailable (commit 3's UI reads
        it from here)."""
        from scraper.api.readers import _job_status_payload
        from scraper.models import ScrapeJob

        job = ScrapeJob.objects.create(
            url="https://truesociety.com/", site_folder="truesociety-com",
            fields_unavailable=["price"],
        )
        payload = _job_status_payload(job)
        assert payload.get("fields_unavailable") == ["price"]


# ── partner persist: declared columns exempt + all-declared safeguard ──────


@pytest.mark.django_db
class TestPartnerPersist:
    def _job(self, declared, fields=None):
        from scraper.models import ScrapeJob

        return ScrapeJob.objects.create(
            url="https://truesociety.com/", site_folder="truesociety-com",
            target_fields=list(fields or []),
            fields_unavailable=list(declared),
        )

    def _records(self):
        return _rows(4)

    def test_declared_column_exempt_from_refusal(self):
        job = self._job(["price"])
        from scraper.api.sample_persist import _null_core_fields

        assert _null_core_fields(job, self._records()) == []

    def test_undeclared_null_core_still_refuses(self):
        job = self._job([])
        from scraper.api.sample_persist import _null_core_fields

        assert _null_core_fields(job, self._records()) == ["price"]

    def test_all_declared_core_safeguard(self):
        """When every JUDGED core column (the job's contract ∩ registry
        core) is declared (an all-unavailable contract), the sample gate
        refuses — an all-declared sample is not a sample."""
        from scraper.api.sample_persist import _all_core_declared

        contract = ["price", "availability", "currency"]
        job = self._job(contract, fields=contract)
        assert _all_core_declared(job, self._records()) is True

        job = self._job(["price"], fields=contract)
        assert _all_core_declared(job, self._records()) is False


# ── source pins (the wiring sites the heavy node tests cannot reach) ────────


_GRAPH_SRC = open(os.path.join(ROOT, "webapp/agents/graph.py")).read()
_TASKS_SRC = open(os.path.join(ROOT, "webapp/scraper/tasks.py")).read()


class TestSourcePins:
    def test_writer_ledgers_remediation_fields(self):
        """P1-3 RED: fingerprints cannot map back to fields — the writer's
        B3 bookkeeping must ALSO ledger the target FIELD names."""
        assert 'update["remediation_fields_seen"]' in _GRAPH_SRC, (
            "the writer node must ledger remediation target fields (the "
            "declaration trigger's one-honest-remap-shot evidence)"
        )

    def test_tester_node_declares_at_return_exit(self):
        """F8 RED: routers return bare strings — the declaration must be
        stamped in the tester NODE (single return exit, post verdict
        mutation)."""
        assert "_declare_unavailable_fields" in _GRAPH_SRC, (
            "the tester node must call the declaration helper before its "
            "return update"
        )

    def test_finalize_copies_state_declaration(self):
        """P1-4 belt-and-braces: _finalize_job copies the declared list from
        the graph checkpoint to the job row."""
        assert 'final_state.get("fields_unavailable")' in _TASKS_SRC, (
            "_finalize_job must copy fields_unavailable from checkpoint state"
        )

    def test_declared_channels_in_state(self):
        """wave-56b/wave-40 rule: undeclared keys are silently stripped."""
        state_src = open(os.path.join(ROOT, "webapp/agents/state.py")).read()
        assert "fields_unavailable" in state_src
        assert "remediation_fields_seen" in state_src


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
