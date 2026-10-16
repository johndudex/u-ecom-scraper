"""[wave-66 F2] Writer-window economics: reserve the tester floor, salvage any
post-window parseable draft, and never run the abort arms after a salvage.

Prod proof (job 1419, 2026-10-15, ledger row 19): the baccarat /b/ catalog job
burned 3h30m. The writer's progress-escalation window SUCCEEDED — a parseable,
tester-verified draft was on disk and the salvage branch reset the death
ledgers — and the node STILL ran the 2-strike abort arms below it: the phase
was notified "failed", skip_approvals spent a SECOND finisher window on a 447s
clamp, and the job died in cleanup with the salvaged draft untested. The
abort arms must be caller-guarded behind ``if _esc is None:``. Two companion
faces ride the same wave:

- F2a: ``_effective_timeout`` grows a trailing ``reserve_s`` (default 0.0) so
  late-job writer windows cannot eat the code_tester's 900s floor; a window
  that cannot leave the floor is refused up front as a NAMED BudgetRefused.
- F2b: in the escalation helper, ANY post-invoke failure (a raising
  persist/log call, an incomplete invocation) must not discard a draft that
  PARSES on disk — the parse-only salvage criterion. The entry gate (refuse
  to spend the window on an already-broken draft) is unchanged.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave66_salvage_guard.py -q'
"""
from __future__ import annotations

import importlib
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

graph = importlib.import_module("agents.graph")  # noqa: E402

SLUG = "revolveclothing-com-au"
PARSEABLE = "X = 1\n"
DEAD_RESULT = {
    "_error": "wall-clock timeout after 900s base (thread stopped at 900s)",
    "_error_class": "WallClockTimeout",
    "messages": [],
}
HEALTHY = {"messages": [types.SimpleNamespace(content="done")]}


class FakeAgent:
    def __init__(self, result=None):
        self.result = result or HEALTHY
        self.invocations = []

    def invoke(self, messages, *a, **k):
        self.invocations.append(messages)
        return self.result


@pytest.fixture()
def esc_env(tmp_path, monkeypatch):
    """Workspace with a parseable draft + hermetic helper side effects."""
    ws = tmp_path / "workspace" / SLUG
    ws.mkdir(parents=True)
    (ws / "scraper_draft.py").write_text(PARSEABLE)
    monkeypatch.setattr(graph, "_get_project_root", lambda: str(tmp_path))
    monkeypatch.setattr(graph, "_start_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_stop_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_log_event_row", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_persist_agent_logs", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_log_writer_embed_row", lambda *a, **k: None)
    import src.artifacts as art

    snaps = []
    monkeypatch.setattr(art, "write", lambda key, data: snaps.append(key))
    return {"root": tmp_path, "snaps": snaps}


# ═══════════════════════════════════════════════════════════════════════════
# F2b — the escalation helper: any post-invoke failure must not discard a
# parseable draft
# ═══════════════════════════════════════════════════════════════════════════


class TestEscalationHelperSalvage:
    def _healthy_invoke(self, monkeypatch, record=None):
        def fake_invoke(agent, messages, cfg, phase, job_id, **k):
            if record is not None:
                record.update(k)
                record["timeout"] = k.get("timeout")
            return dict(HEALTHY)

        monkeypatch.setattr(graph, "_invoke_agent_with_timeout", fake_invoke)

    def test_persist_raise_after_healthy_window_still_salvages(
        self, esc_env, monkeypatch
    ):
        """PRIMARY arm (prod 1419 class): the window landed a parseable draft,
        then the persist blew up — the old outer-except returned None and the
        caller's abort path destroyed the salvage."""
        monkeypatch.setattr(graph, "create_code_writer", lambda *a, **k: FakeAgent())
        self._healthy_invoke(monkeypatch)

        def boom(*a, **k):
            raise RuntimeError("session log write failed")

        monkeypatch.setattr(graph, "_persist_agent_logs", boom)
        out = graph._run_writer_progress_escalation({}, {}, SLUG, 419, 1200)
        assert out is not None, (
            "a parseable post-window draft must salvage even when the log "
            "persist raises — None sends the caller's abort arms after a "
            "converging run (1419)"
        )
        assert any("scraper-draft-419" in str(k) for k in esc_env["snaps"]), (
            "salvage must FM-snapshot the draft of record"
        )

    @pytest.mark.parametrize("patch_name", [
        "_log_writer_embed_row",
        "_log_event_row",
    ], ids=["embed-row-raise", "event-row-raise"])
    def test_log_row_raise_after_healthy_window_still_salvages(
        self, esc_env, monkeypatch, patch_name
    ):
        monkeypatch.setattr(graph, "create_code_writer", lambda *a, **k: FakeAgent())
        self._healthy_invoke(monkeypatch)

        def boom(*a, **k):
            raise RuntimeError("event log write failed")

        monkeypatch.setattr(graph, patch_name, boom)
        out = graph._run_writer_progress_escalation({}, {}, SLUG, 419, 1200)
        assert out is not None, (
            f"a raising {patch_name} must not discard a parseable draft"
        )

    def test_incomplete_invocation_with_parseable_draft_salvages(
        self, esc_env, monkeypatch
    ):
        """Parse-only criterion (plan of record): the window died mid-flight
        but the draft ON DISK parses — fall to the test ladder instead of the
        abort arms. The entry gate still refuses to spend the window on a
        broken draft; only the post-window classification changed."""
        monkeypatch.setattr(graph, "create_code_writer", lambda *a, **k: FakeAgent())
        monkeypatch.setattr(
            graph, "_invoke_agent_with_timeout", lambda *a, **k: dict(DEAD_RESULT)
        )
        out = graph._run_writer_progress_escalation({}, {}, SLUG, 419, 1200)
        assert out is not None, (
            "a parseable draft after an incomplete window must salvage — "
            "None routes the caller into the abort arms with a good draft "
            "on disk"
        )

    def test_persist_tolerates_empty_messages(self):
        """[C1-A3] The salvage result shapes (messages=[], _error riding) must
        not raise inside _persist_agent_logs — salvages lean on it."""
        graph._persist_agent_logs({}, {"messages": []}, "code-writer", {})
        graph._persist_agent_logs(
            {}, {"messages": [], "_error": "x", "_error_class": "BudgetRefused"},
            "code-writer", {},
        )

    def test_entry_gate_refuses_unparsable_without_invoking(
        self, esc_env, tmp_path, monkeypatch
    ):
        """[C1-A4] The ENTRY parse gate is unchanged: no window is spent on an
        already-broken draft (only the POST-window classification moved)."""
        (tmp_path / "workspace" / SLUG / "scraper_draft.py").write_text(
            "def broken(:\n"
        )
        fired = []

        def boom(*a, **k):
            fired.append(1)
            raise AssertionError("LLM must not be invoked")

        monkeypatch.setattr(graph, "create_code_writer", boom)
        assert graph._run_writer_progress_escalation({}, {}, SLUG, 419, 1200) is None
        assert not fired

    def test_escalation_invoke_reserves_the_tester_floor(
        self, esc_env, monkeypatch
    ):
        """[F2a-7] The escalation window passes reserve_s=TESTER_WINDOW_FLOOR_S
        so its own clamp cannot eat the tester's floor."""
        record = {}
        monkeypatch.setattr(graph, "create_code_writer", lambda *a, **k: FakeAgent())
        self._healthy_invoke(monkeypatch, record)
        graph._run_writer_progress_escalation({}, {}, SLUG, 419, 1200)
        assert record.get("reserve_s") == graph.TESTER_WINDOW_FLOOR_S, (
            "the escalation window must reserve the tester floor out of its "
            "clamp — the join-only reserve cannot reach a refused clamp"
        )
        assert record.get("timeout") == 1200
        assert record.get("allow_activity_extension") is False


# ═══════════════════════════════════════════════════════════════════════════
# F2c — the caller-side guard (THE 1419 fix)
# ═══════════════════════════════════════════════════════════════════════════


def _strike2_state(**over):
    st = {
        "job_id": 419,
        "site_slug": SLUG,
        "skip_approvals": True,
        "writer_wall_clock_timeouts": 1,   # this cycle's strike makes 2
        "writer_recursion_deaths": 0,
        "last_tested_draft_fp": "fp-converging",
        "draft_mutated_during_test": False,
        "noop_fix_cycles": 0,
        "writer_escalation_used": False,
    }
    st.update(over)
    return st


@pytest.fixture()
def node_env(tmp_path, monkeypatch, esc_env):
    """Full-node drive seams: everything between _invoke_code_writer entry and
    the healthy exit except the classification logic under test."""
    monkeypatch.setattr(graph, "create_code_writer", lambda *a, **k: FakeAgent())
    monkeypatch.setattr(graph, "_fix_scraper_syntax", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_enforce_cli_contract", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_patch_scraper_output_filter", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_enforce_discovery_import", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_enforce_env_discovery_gate", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_warn_unaddressed_critical_fix", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_log_bloat_tripwire", lambda *a, **k: None)

    def fake_invoke(agent, messages, cfg, phase, job_id, **k):
        # call 1 = the main writer invocation (dies on its window);
        # call 2 = the escalation window (healthy — the 1419 shape).
        fake_invoke.calls += 1
        return dict(HEALTHY) if fake_invoke.calls >= 2 else dict(DEAD_RESULT)

    fake_invoke.calls = 0
    monkeypatch.setattr(graph, "_invoke_agent_with_timeout", fake_invoke)

    notify = []
    monkeypatch.setattr(
        graph, "_notify_phase",
        lambda job_id, phase, status: notify.append((phase, status)),
    )
    finisher = []
    monkeypatch.setattr(
        graph, "_run_draft_finisher",
        lambda *a, **k: (finisher.append(1), None)[1],
    )
    from datetime import timedelta

    from django.utils import timezone

    cfg = {"configurable": {"task_deadline": timezone.now() + timedelta(seconds=20000)}}
    return {
        "cfg": cfg,
        "notify": notify,
        "finisher": finisher,
        "invokes": fake_invoke,
        "snaps": esc_env["snaps"],
    }


class TestCallerGuardBehavioral:
    """Prod 1419: the escalation window SUCCEEDED and the node still ran the
    abort arms — phase notified failed, a second (clamped to 447s) finisher
    window burned, and cleanup destroyed the salvaged draft. After the guard,
    a salvage routes to the healthy exit and the arms only run on _esc None."""

    def test_salvaged_strike2_reaches_the_tester(self, node_env, monkeypatch):
        monkeypatch.setenv("WRITER_PROGRESS_ESCALATION", "1")
        out = graph._invoke_code_writer(_strike2_state(), node_env["cfg"])
        assert getattr(out, "goto", None) == "code_tester", (
            "a salvaged 2-strike must fall through to the healthy exit, not "
            "cleanup (job 1419 died in cleanup with a parseable draft)"
        )
        assert node_env["finisher"] == [], (
            "the abort arms ran after a salvage — the finisher must never "
            "fire behind a successful escalation (1419's 447s clamp)"
        )
        assert ("code_writer", "failed") not in node_env["notify"], (
            "phase telemetry must not report code_writer failed on a "
            "salvaged run"
        )
        update = getattr(out, "update", {}) or {}
        assert update.get("writer_wall_clock_timeouts") == 0
        assert update.get("writer_recursion_deaths") == 0, (
            "the salvage must reset BOTH ledgers"
        )
        assert update.get("writer_escalation_used") is True, (
            "the escalation latch must be stamped when the window is granted"
        )
        assert node_env["invokes"].calls == 2, (
            "exactly one escalation writer build after the dead main window — "
            "no third window behind the guard"
        )
        assert any("scraper-draft-419" in str(k) for k in node_env["snaps"]), (
            "the salvaged draft must be FM-snapshotted"
        )

    def test_salvaged_strike2_interactive_never_interrupts(
        self, node_env, monkeypatch
    ):
        """The interactive face of 1419: today the human_approval arm fires
        AFTER a successful salvage and interrupts with
        interrupt_reason=code_writer_wall_clock — a human approval for a run
        that already converged."""
        monkeypatch.setenv("WRITER_PROGRESS_ESCALATION", "1")
        out = graph._invoke_code_writer(
            _strike2_state(skip_approvals=False), node_env["cfg"]
        )
        assert getattr(out, "goto", None) == "code_tester", (
            "an interactive salvaged run must reach the tester, not interrupt "
            "the operator after the draft already converged"
        )
        update = getattr(out, "update", {}) or {}
        assert not update.get("interrupt_reason"), (
            "no interrupt may ride a salvaged run"
        )


class TestCallerGuardGreenGuards:
    """Non-salvage strike-2 arms stay byte-identical: with the escalation
    gate refusing (flag off), today's honest abort contract must hold."""

    def test_variant_a_flag_off_finisher_refusal_goes_to_cleanup(
        self, node_env, monkeypatch
    ):
        monkeypatch.setenv("WRITER_PROGRESS_ESCALATION", "0")
        out = graph._invoke_code_writer(_strike2_state(), node_env["cfg"])
        assert node_env["finisher"], "flag-off strike-2 must still attempt the finisher"
        assert getattr(out, "goto", None) == "cleanup"
        assert "burned its writer window twice" in str(
            (getattr(out, "update", {}) or {}).get("error_message")
        )

    def test_variant_b_latched_early_exit_skips_the_finisher(
        self, node_env, monkeypatch
    ):
        monkeypatch.setenv("WRITER_PROGRESS_ESCALATION", "0")
        out = graph._invoke_code_writer(
            _strike2_state(writer_finisher_attempted=True), node_env["cfg"]
        )
        assert node_env["finisher"] == [], "the once-per-job latch must hold"
        assert getattr(out, "goto", None) == "cleanup"

    def test_variant_c_flag_off_interactive_goes_to_human_approval(
        self, node_env, monkeypatch
    ):
        monkeypatch.setenv("WRITER_PROGRESS_ESCALATION", "0")
        out = graph._invoke_code_writer(
            _strike2_state(skip_approvals=False), node_env["cfg"]
        )
        assert getattr(out, "goto", None) == "human_approval"
        update = getattr(out, "update", {}) or {}
        assert update.get("interrupt_reason") == "code_writer_wall_clock"


class TestCallerGuardSourcePin:
    """[F2c-1] The guard in source: everything between the escalation call and
    the healthy-reset belongs to ``if _esc is None:`` — implementing the
    ``fall through`` intent the :8974 comment documents (job 1419)."""

    def _arm(self) -> str:
        with open(os.path.join(ROOT, "webapp", "agents", "graph.py")) as fh:
            src = fh.read()
        i = src.index("if _wc + _rec_deaths >= 2:")
        j = src.index("if not _cw_dead:", i)
        return src[i:j]

    def test_abort_arms_sit_behind_the_esc_none_guard(self):
        arm = self._arm()
        esc_i = arm.index("_esc = _run_writer_progress_escalation(")
        guard_i = arm.find("if _esc is None:")
        assert guard_i != -1, (
            "the abort arms are not caller-guarded — a successful escalation "
            "still runs _notify_phase(failed), the finisher, and the "
            "human_approval interrupt (prod job 1419 died exactly here)"
        )
        assert esc_i < guard_i, "the guard must FOLLOW the escalation call"
        # all three abort constructs moved inside the guard
        assert arm.index("_wc_note = (") > guard_i
        assert arm.index('_notify_phase(job_id, "code_writer", "failed")') > guard_i
        assert arm.index("_run_draft_finisher(") > guard_i
        assert arm.index('"code_writer_wall_clock"') > guard_i

    def test_salvage_branch_resets_both_ledgers_before_the_guard(self):
        arm = self._arm()
        guard_i = arm.find("if _esc is None:")
        assert guard_i != -1, "the caller guard is missing entirely"
        wc_i = arm.index('update["writer_wall_clock_timeouts"] = 0')
        rec_i = arm.index('update["writer_recursion_deaths"] = 0')
        assert wc_i < guard_i and rec_i < guard_i, (
            "the salvage branch (pre-guard) must reset BOTH ledgers — the "
            "post-salvage ladder starts clean"
        )


# ═══════════════════════════════════════════════════════════════════════════
# F2d — the soft/hard delta survives the env raise
# ═══════════════════════════════════════════════════════════════════════════


def test_task_budget_soft_hard_delta_is_the_finalize_margin():
    """[F2d-1] The +360s finalize grace must survive any env raise of the
    task limits (16560/16920 in prod, 12960/13320 defaults) — the wave-22
    margin IS that delta."""
    from django.conf import settings

    delta = (
        int(settings.CELERY_TASK_TIME_LIMIT)
        - int(settings.CELERY_TASK_SOFT_TIME_LIMIT)
    )
    assert delta == int(graph.JOB_BUDGET_FINALIZE_MARGIN), (
        "the task soft→hard delta must stay equal to the finalize margin "
        "(360s) — a raised limit that drops the grace kills finalization"
    )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
