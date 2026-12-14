"""[wave-94] Same-site listing-reuse lane — routing guard + M7 + fallback
destination (plan_impl_reuse §3 tests 8/9/10/20; §1.7 route_after_testing).

The reuse guard's invariant: a baseline cycle is ONE tester window — anything
short of a clean certified PASS (the SAME veto list the certified-PASS arm
uses, via the SHARED ``_certified_pass_veto`` helper) plus phase-coverage and
the M7 yield regression routes to the one-shot ``reuse_fallback`` node, never
re-opening writer cycles on the reused draft.

Run: docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest /app/tests/test_wave94_reuse_routing.py -q'
"""
from __future__ import annotations

import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fm_is_project_root(tmp_path, monkeypatch):
    """[R31 fixture] The wave-94 evidence/decision accessors read the archive
    via src.artifacts (the File Master) — the channel setup_workspace's
    _restore_from_archive hydrates exclusively. In tests FM storage IS the
    tmp PROJECT_ROOT tree: file-planting helpers keep working and no test
    ever touches the real File Master. Only `exists`/`read`/`write` are
    stubbed — read_text/read_json/write_text/write_json resolve the module
    globals at call time, so they route through these; tests that capture FM
    writes (fm_captures) override `write` after this fixture cleanly."""
    import src.artifacts as artifacts

    base = tmp_path

    def _p(key):
        return base / str(key)

    monkeypatch.setattr(artifacts, "exists", lambda key: _p(key).is_file())
    monkeypatch.setattr(
        artifacts, "read", lambda key, timeout=None: _p(key).read_bytes()
    )
    monkeypatch.setattr(
        artifacts, "write", lambda key, data: _p(key).write_bytes(data) or 0
    )


RAT_PY = os.path.join(
    ROOT, "webapp", "agents", "nodes", "route_after_testing.py"
)

URL_NEW = "https://reuse-routing.example/collections/new-listing"


def _stamp(**extra):
    base = {
        "stage": "baseline",
        "source_job_id": 17,
        "prior_listing": "https://reuse-routing.example/collections/old",
        "new_listing": URL_NEW,
        "evidence": {
            "evidence_tier_graph": "archive_report_pass",
            "source_discovered": None,
            "source_discovered_rung": None,
        },
        "baseline_attempts": 0,
    }
    base.update(extra)
    return base


def _state(**extra):
    base = {
        "job_id": 0,
        "url": URL_NEW,
        "site_slug": "reuse-routing-example",
        "input_mode": "list_page",
        "search_criteria": URL_NEW,
        "target_fields": ["title", "price"],
        "page_type": "product",
        "test_retry_count": 0,
        "skip_approvals": True,
        "reuse_listing": _stamp(),
    }
    base.update(extra)
    return base


def _fail_report():
    return {
        "overall_assessment": "FAIL",
        "confidence_score": 0.4,
        "ready_for_execution": False,
        "issues": [{"severity": "medium", "message": "prices empty"}],
        "phases_tested": {"phase1_discovery": True},
        "discovery_coverage": {
            "ran_phase1": True,
            "discovered_urls": 12,
            "stop_reason": "complete",
        },
        "results": {"successful_extractions": 2},
    }


def _pass_report(**overrides):
    report = {
        "overall_assessment": "PASS",
        "confidence_score": 0.97,
        "ready_for_execution": True,
        "issues": [],
        "phases_tested": {"phase1_discovery": True},
        "discovery_coverage": {
            "ran_phase1": True,
            "discovered_urls": 60,
            "stop_reason": "complete",
        },
        "results": {"successful_extractions": 5},
    }
    report.update(overrides)
    return report


def route(state):
    from agents.nodes.route_after_testing import route_after_testing

    return route_after_testing(state)


def _fn_block(path: str, fn_name: str) -> str:
    """[test_wave81 idiom] The source block of one top-level function."""
    src = open(path, encoding="utf-8").read()
    m = re.search(
        rf"^def {fn_name}\(.*?(?=^def |\Z)", src, re.DOTALL | re.MULTILINE
    )
    assert m, f"function {fn_name} not found in {path}"
    return m.group(0)


# ─────────────── Test 8: baseline FAIL → reuse_fallback ─────────────────────


class TestBaselineFailRoutesToFallback:
    def test_fail_report_routes_reuse_fallback(self):
        dest = route(_state(test_report=_fail_report()))
        assert dest == "reuse_fallback", (
            "a FAIL verdict on the one baseline cycle must NOT re-open a "
            "writer cycle on the reused draft — the fallback's full build "
            "is the honest destination"
        )

    def test_map_key_registered(self):
        """f13 census shape: the new router literal must be a registered
        conditional-edge destination."""
        import django

        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
        if not django.apps.apps.ready:
            django.setup()
        from agents.graph import build_scrape_graph

        g = build_scrape_graph()
        ends = {}
        for br in getattr(g.builder, "branches", {}).get("code_tester", {}).values():
            ends.update(
                getattr(br, "ends", None) or getattr(br, "path_map", None) or {}
            )
        assert ends.get("reuse_fallback") == "listing_reuse_fallback"

    def test_non_reuse_fail_keeps_today_ladder(self):
        """Byte-compat control: without the stamp the FAIL walks the cascade."""
        st = _state(test_report=_fail_report())
        st.pop("reuse_listing")
        dest = route(st)
        assert dest != "reuse_fallback"


# ─────────────── Test 9: no-report → stage-keyed one-shot fallback ──────────


class TestNoReportOverride:
    def test_no_report_on_baseline_routes_fallback(self):
        """The ONE baseline cycle produced no verdict — today :3319 returns
        'scraper_analyzer' (a writer cycle on the reused draft)."""
        st = _state(test_report=None, test_retry_count=1)
        dest = route(st)
        assert dest == "reuse_fallback"

    def test_no_report_non_reuse_still_scraper_analyzer(self):
        st = _state(test_report=None, test_retry_count=1)
        st.pop("reuse_listing")
        assert route(st) == "scraper_analyzer"

    def test_no_report_second_entry_takes_today_path(self):
        """[D10] After the first fallback (baseline_attempts=1) any later
        re-entry takes today's honest path — the fallback is one-shot."""
        st = _state(
            test_report=None,
            test_retry_count=1,
            reuse_listing=_stamp(baseline_attempts=1, stage="fell_back"),
        )
        assert route(st) == "scraper_analyzer"

    def test_no_report_baseline_attempts_1_stage_still_baseline(self):
        """The human_approval resume hole: an approved re-test re-enters with
        stage still 'baseline' — the COUNTER is what keeps it one-shot."""
        st = _state(
            test_report=None,
            test_retry_count=1,
            reuse_listing=_stamp(baseline_attempts=1),
        )
        assert route(st) == "scraper_analyzer"


# ─────────────── Test 10: PASS-arm exits are stage-keyed ────────────────────


class TestPassArmExits:
    def test_pass_without_phase1_routes_fallback(self):
        """[D4] A PASS whose report lacks phases_tested.phase1_discovery (the
        seed-only shape) — today :3689 returns scraper_analyzer."""
        st = _state(
            test_report=_pass_report(phases_tested={}),
        )
        assert route(st) == "reuse_fallback"

    def test_pass_with_coverage_failure_routes_fallback(self):
        """[D4] A field-PASS downgraded by discovery coverage — today the
        fall-through reaches the strategy cascade."""
        st = _state(
            test_report=_pass_report(
                discovery_coverage={
                    "ran_phase1": True,
                    "discovered_urls": 3,
                    "stop_reason": "dedup_flat",
                }
            ),
        )
        assert route(st) == "reuse_fallback"

    def test_zero_row_pass_routes_fallback_not_cascade(self):
        """[D3] The item-count conjunct rides the SHARED veto helper by
        construction: a 0-row PASS can never be judged clean by the guard
        and dirty by the arm."""
        st = _state(
            test_report=_pass_report(results={"successful_extractions": 0}),
        )
        assert route(st) == "reuse_fallback"

    def test_m7_regressed_pass_routes_fallback(self):
        """[M7] B0 discovered 30 vs the source generation's 100 (<50%)."""
        st = _state(
            test_report=_pass_report(
                discovery_coverage={
                    "ran_phase1": True,
                    "discovered_urls": 30,
                    "stop_reason": "complete",
                }
            ),
            reuse_listing=_stamp(
                evidence={
                    "evidence_tier_graph": "archive_report_pass",
                    "source_discovered": 100,
                    "source_discovered_rung": "prior.product_count",
                }
            ),
        )
        assert route(st) == "reuse_fallback"

    def test_m7_healthy_pass_reaches_execution(self):
        """B0 >= floor × source → the baseline PASS certifies → execution."""
        st = _state(
            test_report=_pass_report(
                discovery_coverage={
                    "ran_phase1": True,
                    "discovered_urls": 60,
                    "stop_reason": "complete",
                }
            ),
            reuse_listing=_stamp(
                evidence={
                    "evidence_tier_graph": "archive_report_pass",
                    "source_discovered": 100,
                    "source_discovered_rung": "prior.product_count",
                }
            ),
        )
        assert route(st) == "field_confirmation"

    def test_mutated_verdict_pass_routes_fallback(self):
        """[R17 M3] The PASS describes a draft that no longer exists — a
        second tester window would judge the same stale production draft."""
        st = _state(
            test_report=_pass_report(),
            draft_mutated_during_test=True,
            mutated_verdict_retests=0,
        )
        assert route(st) == "reuse_fallback"

    def test_mutated_verdict_non_reuse_still_code_tester(self):
        st = _state(
            test_report=_pass_report(),
            draft_mutated_during_test=True,
            mutated_verdict_retests=0,
        )
        st.pop("reuse_listing")
        assert route(st) == "code_tester"

    def test_mutated_verdict_baseline_spent_takes_today_path(self):
        st = _state(
            test_report=_pass_report(),
            draft_mutated_during_test=True,
            mutated_verdict_retests=0,
            reuse_listing=_stamp(baseline_attempts=1),
        )
        assert route(st) == "code_tester"


# ─────────────── D3 tripwire: shared veto helper, no replica ────────────────


class TestSharedVetoHelperTripwire:
    def test_arm_calls_the_shared_helper(self):
        """The certified-PASS arm's condition block MUST call
        ``_certified_pass_veto`` — comment cross-references are not enough;
        if a future veto is added to the arm without the helper, this fails."""
        block = _fn_block(RAT_PY, "route_after_testing")
        assert "_certified_pass_veto(" in block, (
            "the certified-PASS arm must derive its veto list from the SHARED "
            "_certified_pass_veto helper (R19 #9 / D3 — a replica would drift)"
        )

    def test_guard_adds_only_the_two_named_conjuncts(self):
        """The reuse guard's decision comes from the SHARED helper plus the
        ONLY two additions (M7 + phase-coverage) — it must not re-derive any
        veto conjunct of its own."""
        block = _fn_block(RAT_PY, "route_after_testing")
        # anchor on the guard's own marker (the no-report override also uses
        # the stage predicate, earlier in the function)
        anchor = block.index("THE REUSE GUARD")
        guard = block[anchor:]
        guard = guard[: guard.index('return "reuse_fallback"') + 30]
        assert "_certified_pass_veto(" in guard
        assert "_m7_source_regression(" in guard
        assert "_reuse_phase1_tested(" in guard
        assert "if _veto or _m7_bad or not _phase_ok:" in guard, (
            "the guard's decision must be exactly veto + M7 + phase-coverage"
        )
        for forbidden in (
            "not _contract_bad", "not _count_regression", "not _volume_reason",
            "not _det_blockers", "not high_severity",
            "_extracted_item_count(report) > 0", "ready_for_execution",
            "MIN_CONFIDENCE_PASS or", "MIN_CONFIDENCE_PARTIAL",
        ):
            assert forbidden not in guard, (
                f"the reuse guard must NOT re-derive {forbidden!r} — the veto "
                "list comes from the shared helper verbatim (R19 #9/D3)"
            )

    def test_no_replica_of_the_veto_conjunction(self):
        """The raw veto chain is GONE from the router body — both consumers
        (the guard and the certified-PASS arm) call the shared helper, and
        the helper is consulted exactly twice."""
        block = _fn_block(RAT_PY, "route_after_testing")
        assert "and _extracted_item_count(report) > 0" not in block, (
            "the raw veto conjunction must live ONLY inside "
            "_certified_pass_veto — a second copy in the router is the "
            "replica-drift this wave forbids (R19 #9/D3)"
        )
        assert block.count("_certified_pass_veto(") == 2, (
            "exactly two consumers: the reuse guard and the certified-PASS "
            "arm (found %d)" % block.count("_certified_pass_veto(")
        )


# ─────────────── Test 20: M7 details ────────────────────────────────────────


class TestM7SourceRegression:
    def test_rung0_product_count_regression(self, tmp_path):
        """[R19 #4] prior.product_count=100, archive report WITHOUT discovery
        fields, B0=30 → regressed."""
        from agents.nodes.route_after_testing import _m7_source_regression

        st = _state(
            test_report=_pass_report(
                discovery_coverage={
                    "ran_phase1": True,
                    "discovered_urls": 30,
                    "stop_reason": "complete",
                }
            ),
            reuse_listing=_stamp(
                evidence={
                    "evidence_tier_graph": "archive_report_pass",
                    "source_discovered": 100,
                    "source_discovered_rung": "prior.product_count",
                }
            ),
        )
        bad, why = _m7_source_regression(st["test_report"], st)
        assert bad is True
        assert "30" in why and "100" in why

    def test_rung0_product_count_healthy(self):
        from agents.nodes.route_after_testing import _m7_source_regression

        st = _state(
            test_report=_pass_report(),
            reuse_listing=_stamp(
                evidence={
                    "evidence_tier_graph": "archive_report_pass",
                    "source_discovered": 100,
                    "source_discovered_rung": "prior.product_count",
                }
            ),
        )
        bad, why = _m7_source_regression(st["test_report"], st)
        assert bad is False

    def test_absent_source_count_skipped(self, caplog):
        """No source count → SKIPPED (logged + cascade row), never a fail and
        never a silent pass."""
        from agents.nodes.route_after_testing import _m7_source_regression

        st = _state(test_report=_pass_report())
        bad, why = _m7_source_regression(st["test_report"], st)
        assert bad is False
        assert "skipped" in why

    def test_d9a_inconclusive_probe_skipped_verdict_stands(self):
        """[D9a] A PASS report with NO discovery_coverage key at all → M7
        SKIPPED — the verdict stands."""
        from agents.nodes.route_after_testing import _m7_source_regression

        report = _pass_report()
        report.pop("discovery_coverage")
        st = _state(
            test_report=report,
            reuse_listing=_stamp(
                evidence={
                    "evidence_tier_graph": "archive_report_pass",
                    "source_discovered": 100,
                    "source_discovered_rung": "prior.product_count",
                }
            ),
        )
        bad, why = _m7_source_regression(report, st)
        assert bad is False
        assert "skipped" in why

    def test_b1_extracted_count_not_consulted(self):
        """A low results.successful_extractions with a healthy B0 must NOT
        read as a regression (B1 is tester-sample-bounded)."""
        from agents.nodes.route_after_testing import _m7_source_regression

        st = _state(
            test_report=_pass_report(
                results={"successful_extractions": 1},
            ),
            reuse_listing=_stamp(
                evidence={
                    "evidence_tier_graph": "archive_report_pass",
                    "source_discovered": 100,
                    "source_discovered_rung": "prior.product_count",
                }
            ),
        )
        bad, _why = _m7_source_regression(st["test_report"], st)
        assert bad is False

    def test_list_form_coverage_counted(self):
        """A list-shaped discovered_urls is len()'d (the :2541 precedent)."""
        from agents.nodes.route_after_testing import _m7_source_regression

        st = _state(
            test_report=_pass_report(
                discovery_coverage={
                    "ran_phase1": True,
                    "discovered_urls": [f"https://s.example/p/{i}" for i in range(10)],
                    "stop_reason": "complete",
                }
            ),
            reuse_listing=_stamp(
                evidence={
                    "evidence_tier_graph": "archive_report_pass",
                    "source_discovered": 100,
                    "source_discovered_rung": "prior.product_count",
                }
            ),
        )
        bad, _why = _m7_source_regression(st["test_report"], st)
        assert bad is True

    def test_non_reuse_state_m7_not_consulted(self):
        """The _narrowed band and the shared comparator stay byte-identical —
        M7 is reuse-arm-local."""
        from agents.nodes.route_after_testing import _m7_source_regression

        st = _state(test_report=_pass_report())
        st.pop("reuse_listing")
        bad, why = _m7_source_regression(st["test_report"], st)
        assert bad is False
        assert "skipped" in why

    def test_m7_floor_constant_value(self):
        from agents.nodes.route_after_testing import _REUSE_M7_YIELD_FLOOR

        assert _REUSE_M7_YIELD_FLOOR == 0.5


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
