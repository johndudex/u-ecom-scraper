"""[2026-11-05 F2] Execution-wall clamp + pre-exec budget gate.

The workbook's SoftTimeLimit rows (~18): run_execution read NONE of the
task-scoped job budget — its legal walls (EXECUTION_TIMEOUT=3600,
EXECUTION_MAX_TIMEOUT=9600, item budget 3000) could ALL outrun the
CELERY_TASK_SOFT_TIME_LIMIT=12960s soft limit when execution entered late in
a job. The kill then landed as SoftTimeLimitExceeded (billiard exception,
output lost) instead of a named, budget-aware finalize.

Fix shape (plan v3 F2, critique rounds 1-3):
- pure ``_execution_wall_clocks`` clamps both walls via the EXISTING
  ``_effective_timeout`` (graph.py:3769, margin JOB_BUDGET_FINALIZE_MARGIN);
- the gate lives at run_execution ENTRY (the single choke point — the
  pre_execution_approval node is gone; FOUR Command routes plus the normal
  edge all land here, graph.py:13574-13581): a 0.0-breach skips the
  subprocess entirely and returns an honest named FAILED (never
  ``start + 0`` insta-kill);
- the in-process env budget and the browser_service lane timeout thread the
  clamped walls; the category-leg lane aligns via an override param.
"""
from __future__ import annotations

import inspect
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402


# ─── the pure clamp ──────────────────────────────────────────────────────────


class TestExecutionWallClocks:
    def test_no_deadline_stamped_is_a_noop(self):
        from agents.nodes.run_execution import _execution_wall_clocks

        hard, total, breach = _execution_wall_clocks(None, 1000.0, 3600.0, 9600.0)
        assert (hard, total, breach) == (3600.0, 9600.0, None)

    def test_far_deadline_leaves_walls_unchanged(self):
        from agents.nodes.run_execution import _execution_wall_clocks

        # deadline 4h out: remaining (14400-360) > 3600 → walls unchanged
        hard, total, breach = _execution_wall_clocks(1000.0 + 14400, 1000.0,
                                                     3600.0, 9600.0)
        assert (hard, total, breach) == (3600.0, 9600.0, None)

    def test_tight_deadline_clamps_hard_and_total(self):
        from agents.nodes.run_execution import _execution_wall_clocks

        # remaining = 2000 - 360 = 1640 → both walls clamp to it
        hard, total, breach = _execution_wall_clocks(1000.0 + 2000, 1000.0,
                                                     3600.0, 9600.0)
        assert breach is None
        assert hard == pytest.approx(1640.0)
        assert total <= hard

    def test_exhausted_budget_returns_zero_walls_and_a_named_breach(self):
        from agents.nodes.run_execution import _execution_wall_clocks

        # deadline already past the margin → skip execution entirely
        hard, total, breach = _execution_wall_clocks(1000.0 + 100, 1000.0,
                                                     3600.0, 9600.0)
        assert hard == 0.0 and total == 0.0
        assert breach and "exhausted" in breach

    def test_extension_ceiling_clamps_to_remaining_budget_not_the_hard_wall(self):
        from agents.nodes.run_execution import _execution_wall_clocks

        # remaining = 5000 - 360 = 4640: the ceiling clamps to the BUDGET
        # (4640) and may legitimately exceed the base hard wall (job-315
        # progress-line extensions outrun the base wall by design).
        hard, total, _ = _execution_wall_clocks(1000.0 + 5000, 1000.0,
                                                3600.0, 9600.0)
        assert hard == 3600.0
        assert total == pytest.approx(4640.0)

    def test_ceiling_never_outruns_the_budget(self):
        from agents.nodes.run_execution import _execution_wall_clocks

        # tight budget: ceiling clamps with the wall
        hard, total, _ = _execution_wall_clocks(1000.0 + 2000, 1000.0,
                                                3600.0, 9600.0)
        assert total <= hard


# ─── the entry gate + lane threading (source contracts) ─────────────────────


class TestRunExecutionBudgetGate:
    def _mod(self):
        # agents.nodes re-exports the run_execution FUNCTION on the package
        # (shadowing the submodule for `import ... as`) — resolve the real
        # module via importlib.
        import importlib

        return importlib.import_module("agents.nodes.run_execution")

    def _src(self, fn_name="run_execution"):
        return inspect.getsource(getattr(self._mod(), fn_name))

    def test_run_execution_accepts_optional_config(self):
        sig = inspect.signature(self._mod().run_execution)
        assert "config" in sig.parameters
        assert sig.parameters["config"].default is None

    def test_entry_gate_clamps_before_any_subprocess(self):
        src = self._src()
        # the clamp runs inside run_execution itself (single choke point)
        assert "_execution_wall_clocks(" in src

    def test_breach_skips_the_subprocess_with_a_named_failure(self):
        src = self._src()
        assert "Job budget exhausted before execution" in src
        # never start a process with a zero wall
        assert "start + 0" not in src

    def test_inprocess_lane_threads_the_clamped_item_budget(self):
        # caller hands the clamped item budget down; the lane honors it
        assert "item_budget_seconds=_clamped_item" in self._src()
        assert "_exec_budget_env(item_budget_seconds)" in self._src("_run_in_process")

    def test_bs_lane_timeout_is_clamped(self):
        # the browser_service lane's wall comes from the clamped pair, not a
        # bare getattr(EXECUTION_TIMEOUT)
        assert "timeout_override=_hard" in self._src()
        assert "if timeout_override:" in self._src("_run_via_browser_service")

    def test_category_lane_aligns_via_the_override(self):
        assert "item_budget_override" in self._src("_run_category_sources")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
