"""[wave-67 W1] Converge-on-complete + finisher handoff.

Prod proof: 1372 (tissot) — the writer's draft was FINAL at 12:38:38 and the
phase still ran to the 2700s INVOKE-TIMEOUT; 2/2 same-day jobs died in
INVOKE-TIMEOUT and passed via salvage anyway. 1368 (paulsmith) — a full
45min re-window duplicated work the bounded DRAFT-FINISHER verified in 1.0min
with ZERO edits. A first window death that left a PARSEABLE draft is a
converge candidate, not a blind-retry trigger: arm the bounded finisher
BEFORE the test ladder.

Guards (plan W1, all four mandatory):
1. The tester stays SOLE verdict authority — the converged draft rides the
   normal usable-draft path to code_tester like any draft (the real-item bar
   at execution time is untouched).
2. Converge artifacts are job-generation-scoped (the finisher snapshots
   ``scraper-draft-{job_id}.py``) and the arm is REFUSED while
   ``draft_mutated_during_test`` is live.
3. No converge while a repair loop is mid-flight (``test_retry_count > 0``).
4. Ships after L1 (lease semantics committed).

Trigger set = the wave-66 abort triggers verbatim: WallClockTimeout with a
valid on-disk draft, first strike, once per job. NOT free-form stall
heuristics; recursion deaths keep their own routing. Fallback when the
finisher fails = a TRUE full window (fresh graph re-entry through
scraper_analyzer) that does NOT consume a retry count — once per job, and
the strike stays ledged so a second death is strike-2.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_w1_converge_handoff.py -q'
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

SLUG = "w1-converge-example-com"
PARSEABLE = "X = 1\n"
DEAD_WALL = {
    "_error": "wall-clock timeout after 1800s base (thread stopped at 2700s)",
    "_error_class": "WallClockTimeout",
    "messages": [],
}
DEAD_RECURSION = {
    "_error": "Recursion limit of 25 reached",
    "_error_class": "GraphRecursionError",
    "messages": [],
}
HEALTHY = {"messages": [types.SimpleNamespace(content="done")]}


def _strike1_state(**over):
    """First writer window death of the cycle: no prior strikes, no repair
    loop, nothing latched."""
    st = {
        "job_id": 421,
        "site_slug": SLUG,
        "skip_approvals": True,
        "writer_wall_clock_timeouts": 0,  # this cycle's death makes strike 1
        "writer_recursion_deaths": 0,
        "test_retry_count": 0,
        "draft_mutated_during_test": False,
        "writer_converge_attempted": False,
        "writer_converge_fallback_used": False,
    }
    st.update(over)
    return st


@pytest.fixture()
def w1_env(tmp_path, monkeypatch):
    """Workspace with a parseable draft + the full-node seams, mirroring the
    wave-66 harness. ``box["finisher_result"]`` controls the converge pass."""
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

    monkeypatch.setattr(graph, "create_code_writer", lambda *a, **k: FakeAgent())
    monkeypatch.setattr(graph, "_fix_scraper_syntax", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_enforce_cli_contract", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_patch_scraper_output_filter", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_enforce_discovery_import", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_enforce_env_discovery_gate", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_warn_unaddressed_critical_fix", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_log_bloat_tripwire", lambda *a, **k: None)

    def fake_invoke(agent, messages, cfg, phase, job_id, **k):
        # call 1 = the main writer invocation (dies on its window); any later
        # call is a fresh window and returns healthy.
        fake_invoke.calls += 1
        return dict(HEALTHY) if fake_invoke.calls >= 2 else dict(DEAD_WALL)

    fake_invoke.calls = 0
    monkeypatch.setattr(graph, "_invoke_agent_with_timeout", fake_invoke)

    notify = []
    monkeypatch.setattr(
        graph, "_notify_phase",
        lambda job_id, phase, status: notify.append((phase, status)),
    )
    finisher = []
    box = {"finisher_result": dict(HEALTHY)}

    def fake_finisher(*a, **k):
        finisher.append(1)
        return box["finisher_result"]

    monkeypatch.setattr(graph, "_run_draft_finisher", fake_finisher)

    from datetime import timedelta

    from django.utils import timezone

    cfg = {
        "configurable": {
            "task_deadline": timezone.now() + timedelta(seconds=20000)
        }
    }
    return {
        "cfg": cfg,
        "notify": notify,
        "finisher": finisher,
        "box": box,
        "snaps": snaps,
    }


class FakeAgent:
    def invoke(self, messages, *a, **k):
        return {"messages": [types.SimpleNamespace(content="ok")]}


class TestConvergeHandoff:
    def test_first_wall_death_with_parseable_draft_arms_the_finisher(
        self, w1_env
    ):
        """The W1 trigger, verbatim: INVOKE-TIMEOUT + valid on-disk draft →
        the bounded finisher verification pass runs BEFORE the test ladder,
        and its salvage reaches the tester with clean ledgers."""
        out = graph._invoke_code_writer(_strike1_state(), w1_env["cfg"])
        assert w1_env["finisher"] == [1], (
            "a first wall-clock death with a parseable draft must arm the "
            "bounded finisher (1368: a 45min re-window duplicated what the "
            "finisher verified in 1min)"
        )
        assert getattr(out, "goto", None) == "code_tester", (
            "the tester stays SOLE verdict authority — the converged draft "
            "must ride the normal usable-draft path"
        )
        update = getattr(out, "update", {}) or {}
        assert update.get("writer_converge_attempted") is True
        assert update.get("writer_wall_clock_timeouts") == 0, (
            "a salvaged converge is a healthy cycle — the strike ledger resets"
        )
        assert ("code_writer", "failed") not in w1_env["notify"]

    def test_converge_failure_falls_back_to_true_full_window(self, w1_env):
        """Finisher failed on a parseable draft → a TRUE full window via the
        graph's own re-entry (scraper_analyzer), NOT a retry-count consumer
        and NOT a blind test of a draft the finisher could not verify."""
        w1_env["box"]["finisher_result"] = None
        out = graph._invoke_code_writer(_strike1_state(), w1_env["cfg"])
        assert getattr(out, "goto", None) == "scraper_analyzer", (
            "the fallback is a true full window through the graph's own "
            "cascade re-entry"
        )
        update = getattr(out, "update", {}) or {}
        assert update.get("writer_converge_attempted") is True
        assert update.get("writer_converge_fallback_used") is True
        assert "test_retry_count" not in update, (
            "the fallback window must NOT consume a retry count — window "
            "deaths ledger strikes, retry counts belong to tester repairs"
        )
        assert update.get("writer_wall_clock_timeouts") == 1, (
            "the strike stays ledged — a second death is strike-2"
        )


class TestConvergeGuards:
    """Every plan guard refuses the arm; refusal keeps today's routing."""

    def test_no_converge_while_repair_loop_live(self, w1_env):
        out = graph._invoke_code_writer(
            _strike1_state(test_retry_count=1), w1_env["cfg"]
        )
        assert w1_env["finisher"] == [], "guard 3: repair loop mid-flight"
        assert getattr(out, "goto", None) == "code_tester"
        update = getattr(out, "update", {}) or {}
        assert update.get("writer_wall_clock_timeouts") == 1

    def test_no_converge_while_draft_mutated_under_test(self, w1_env):
        out = graph._invoke_code_writer(
            _strike1_state(draft_mutated_during_test=True), w1_env["cfg"]
        )
        assert w1_env["finisher"] == [], "guard 2: mutation under a live test"
        assert getattr(out, "goto", None) == "code_tester"

    def test_no_converge_on_recursion_death(self, w1_env, monkeypatch):
        """The trigger is INVOKE-TIMEOUT verbatim — recursion deaths keep
        their own ledger and routing."""

        def rec_invoke(agent, messages, cfg, phase, job_id, **k):
            return dict(DEAD_RECURSION)

        monkeypatch.setattr(graph, "_invoke_agent_with_timeout", rec_invoke)
        out = graph._invoke_code_writer(_strike1_state(), w1_env["cfg"])
        assert w1_env["finisher"] == [], "recursion deaths never converge"
        update = getattr(out, "update", {}) or {}
        assert update.get("writer_recursion_deaths") == 1

    def test_converge_fires_once_per_job(self, w1_env):
        out = graph._invoke_code_writer(
            _strike1_state(writer_converge_attempted=True), w1_env["cfg"]
        )
        assert w1_env["finisher"] == [], "the converge latch is once per job"
        assert getattr(out, "goto", None) == "code_tester"

    def test_spent_fallback_tests_the_draft_as_is(self, w1_env):
        """After the fallback window was spent, a first-death-with-draft keeps
        today's routing (test the draft) — no second fallback."""
        out = graph._invoke_code_writer(
            _strike1_state(
                writer_converge_attempted=True,
                writer_converge_fallback_used=True,
            ),
            w1_env["cfg"],
        )
        assert w1_env["finisher"] == []
        assert getattr(out, "goto", None) == "code_tester"

    def test_no_converge_on_unparsable_draft(self, w1_env, tmp_path):
        """The trigger is a VALID on-disk draft verbatim — an unparsable draft
        is a rewrite case, not a verification case; the finisher is never
        asked."""
        draft = tmp_path / "workspace" / SLUG / "scraper_draft.py"
        draft.write_text("def broken(:\n    pass\n")
        out = graph._invoke_code_writer(_strike1_state(), w1_env["cfg"])
        assert w1_env["finisher"] == [], "unparsable draft never converges"
        update = getattr(out, "update", {}) or {}
        assert "writer_converge_attempted" not in update


class TestConvergeSourcePins:
    def _src(self) -> str:
        with open(os.path.join(ROOT, "webapp", "agents", "graph.py")) as fh:
            return fh.read()

    def test_converge_arm_sits_inside_the_window_death_block(self):
        src = self._src()
        i_conv = src.index("[WRITER-CONVERGE]")
        i_strike2 = src.index("if _wc + _rec_deaths >= 2:")
        assert i_conv < i_strike2, (
            "the converge arm must run before the strike-2 machinery so a "
            "salvaged first death never reaches the abort arms"
        )

    def test_fallback_targets_the_cascade_reentry(self):
        src = self._src()
        i_conv = src.index("[WRITER-CONVERGE]")
        slice_ = src[i_conv : i_conv + 4000]
        assert 'goto="scraper_analyzer"' in slice_, (
            "the fallback must be a true full window through the graph's "
            "cascade re-entry"
        )


class TestConvergePrompt:
    def test_writer_prompt_carries_the_converge_clause(self):
        """Half one of converge-on-complete: the writer's contract tells it
        to STOP when the artifact set is complete (the node-side finisher
        handoff is the guarantee; the prompt is the cheap first line)."""
        path = os.path.join(ROOT, ".opencode", "agents", "code-writer.md")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        assert "Converge-on-complete" in src, (
            "the writer contract must carry the done-signal: complete artifact "
            "set → one bounded verification pass → final answer, stop calling "
            "tools (1372: draft FINAL at 12:38, window ran to 2700s expiry)"
        )
        assert "FINAL ANSWER" in src or "final answer" in src
