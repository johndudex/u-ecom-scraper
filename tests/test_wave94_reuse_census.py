"""[wave-94] Same-site listing-reuse lane — RED census (plan_impl_reuse §3
test 23; R19 #10/D5 extensions + R3-3 veto-conjunct suites + R24 C1/C3
corrections).

Purpose: prove the reused suites stay green. RED is N/A (it runs green
suites) — its RED value is that it FAILS if any pin breaks post-change. The
REAL assertions live in the existing suites; this driver re-runs them against
the working tree. Every suite below pins a seam this wave edits:

- check_tracker (the drift arm + the 4-tuple): wave932 D4, wave82 nav-rerun,
  wave81 lane-3, wave76 G1, full_rerun, wave55-intake (identity arm);
- setup_workspace (restore skips + seed skip): wave51 search-seed, artifact
  copy guards (the :425 navigation line), wave26 seed lifecycle (W26-2),
  wave932 D3 (the materializer);
- run_execution (chain gates): job310, probe listing retry, job85/job65,
  wave61, wave50, wave40 checkpoint (verified-no-change);
- route_after_testing (shared veto + guard + M7): f15, f19, cli-contract,
  draft-corruption, wave74/71/72/67 veto-conjunct suites, wave80, wave68,
  wave15, wave67 q4, maintenance lock;
- subagents (tester message): wave26 tester prompt contract;
- intake dedupe (webapp): the site-complete precondition's own suite (R24 C1).

The MCP guard suite (mcp_service/tests/test_wave86_mcp_all_users.py) runs in
the MCP SERVICE container (fastmcp is deliberately absent from django) —
skipped here with the container name in the reason (R7 recon).

Run: docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest /app/tests/test_wave94_reuse_census.py -q'
"""
from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (label, path relative to repo root)
CORE_SUITES = [
    ("wave55-intake (identity arm + must-NOT-flip pins)",
     "webapp/tests/test_wave55_intake_resume_path.py"),
    ("wave82 nav-rerun (pinned 4-tuple)", "tests/test_wave82_nav_rerun.py"),
    ("wave76 G1 site matching", "tests/test_wave76_g1_site_matching.py"),
    ("wave932 D4 stale-artifact resume", "tests/test_wave932_d4_stale_artifact_resume.py"),
    ("full rerun (:162-180 source-assert)", "tests/test_full_rerun.py"),
    ("wave81 lane-3 patch", "tests/test_wave81_lane3_patch.py"),
    ("wave68 writer loop breakers", "tests/test_wave68_writer_loop_breakers.py"),
    ("wave15 cleanup bound", "tests/test_wave15_cleanup_bound.py"),
    ("wave67 q4 admission", "tests/test_wave67_q4_admission.py"),
    ("wave80 lane2 reextract", "tests/test_wave80_lane2_reextract.py"),
    ("maintenance lock", "tests/test_maintenance_lock.py"),
]

EXTENSION_SUITES = [
    ("wave51 search seed (_seed_urls_for_workspace)", "tests/test_wave51_search_seed.py"),
    ("wave26 tester prompt contract", "tests/test_wave26_tester_prompt_contract.py"),
    ("wave26 seed lifecycle (W26-2)", "tests/test_wave26_seed_lifecycle.py"),
    ("wave932 D3 seed staging", "tests/test_wave932_d3_seed_staging.py"),
    ("wave40 checkpoint reuse", "tests/test_wave40_checkpoint_reuse.py"),
    ("CLI contract", "tests/test_cli_contract.py"),
    ("f15 ground truth", "tests/test_f15_ground_truth.py"),
    ("draft corruption gates", "tests/test_draft_corruption_gates.py"),
    ("f19 exhausted status", "tests/test_f19_exhausted_status.py"),
    ("probe listing retry", "tests/test_probe_listing_retry.py"),
    ("job85 zero-yield gates", "tests/test_job85_zero_yield_gates.py"),
    ("job65 zero-yield gate", "tests/test_job65_zero_yield_gate.py"),
    ("wave61 seed demotion", "tests/test_wave61_seed_demotion.py"),
    ("wave50 search env gate", "tests/test_wave50_search_env_gate.py"),
    ("job310 listing priority", "tests/test_job310_listing_priority.py"),
    ("artifact copy guards (restore block)", "tests/test_artifact_copy_guards.py"),
    ("api docs views (spec-yaml pins)", "tests/test_api_docs_views.py"),
    ("intake site dedupe (R24 C1)", "webapp/tests/test_intake_site_dedupe.py"),
]

VETO_CONJUNCT_SUITES = [
    ("wave74 pass-ready executable", "tests/test_wave74_pass_ready_executable.py"),
    ("wave71 terminal pass rescue", "tests/test_wave71_terminal_pass_rescue.py"),
    ("wave71 field-unavail exempt", "tests/test_wave71_field_unavail_exempt.py"),
    ("wave72 field-unavail declared", "tests/test_wave72_field_unavail_declared.py"),
    ("wave71 count-regression scope", "tests/test_wave71_count_regression_scope.py"),
    ("wave67 L2 clean-pass gate", "tests/test_wave67_l2_clean_pass_gate.py"),
]


def _run_pytest(paths):
    # [full-gate compat] --reuse-db: inside the full gate the PARENT pytest
    # session already created test_scraper — a bare subprocess would try to
    # DROP/recreate it and die on "being accessed by other users". --reuse-db
    # reuses the parent's (migrated) DB; pytest-django flushes tables between
    # tests, so parent-committed leftovers cannot leak into a suite.
    res = subprocess.run(
        ["python", "-m", "pytest", *paths, "-q", "--no-header",
         "-p", "no:cacheprovider", "--reuse-db"],
        capture_output=True,
        text=True,
        timeout=3600,
        cwd="/app/webapp",
    )
    return res


class TestReuseCensus:
    def test_core_suites_stay_green(self):
        paths = [os.path.join("/app", rel) for _label, rel in CORE_SUITES]
        res = _run_pytest(paths)
        assert res.returncode == 0, (
            "CORE census broke — a pinned seam regressed:\n" + res.stdout[-4000:]
        )

    def test_extension_suites_stay_green(self):
        paths = [os.path.join("/app", rel) for _label, rel in EXTENSION_SUITES]
        res = _run_pytest(paths)
        assert res.returncode == 0, (
            "EXTENSION census broke — a seam this wave edits regressed:\n"
            + res.stdout[-4000:]
        )

    def test_veto_conjunct_suites_stay_green(self):
        """[R3-3] The certified-PASS veto refactor must keep every
        veto-conjunct suite green."""
        paths = [os.path.join("/app", rel) for _label, rel in VETO_CONJUNCT_SUITES]
        res = _run_pytest(paths)
        assert res.returncode == 0, (
            "VETO-CONJUNCT census broke:\n" + res.stdout[-4000:]
        )

    def test_mcp_guard_suite_container_note(self):
        """The wave-86 MCP suite pins the UpstreamHttpError classification the
        consent lane's _error_parts refactor must not drift — it runs in the
        mcp_service container only (fastmcp deliberately absent from django,
        recon R7). Recorded here so the census is complete."""
        try:
            import fastmcp  # noqa: F401
        except ImportError:
            import pytest

            pytest.skip(
                "mcp_service/tests/test_wave86_mcp_all_users.py runs in the "
                "mcp_service container (fastmcp not installed in django — "
                "deliberate pin conflict, recon R7)"
            )
        res = _run_pytest(["/app/mcp_service/tests/test_wave86_mcp_all_users.py"])
        assert res.returncode == 0, res.stdout[-2000:]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
