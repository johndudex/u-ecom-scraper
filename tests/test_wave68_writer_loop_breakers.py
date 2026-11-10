"""[wave-68 dead-window RCA] Writer loop breakers — jobs 687/688.

Both rehearsal dead windows were SELF-INFLICTED loops that only the
expensive caps killed:

- **688** burned the 602-step recursion budget re-issuing ~100 edit_file
  calls whose ``old_string`` was our own history-elision stub ("SYSTEM
  MARKER — never write this text…", ``subagents._stub_args``) — never
  matchable, all rejected at ~3s/call, 17 minutes of pure waste.
- **687 window 1** wrote for 10 minutes, then churned ~134 read/search
  calls with zero writes for 35 minutes until the 2700s wall clock
  executed the thread (DB-recorded WallClockTimeout, [ZOMBIE-REFUSED]
  tail from the abandoned agent).

Contract under test:

1. A tool-call arg carrying the elision marker gets an EXPLANATORY
   rejection (the mechanism, and the way out) — "old_string not found"
   teaches the model nothing, which is what fed the 688 fixation. The
   rejection streak is counted; the WRITER's pre-model hook terminates
   the window with ``WriterMarkerTrap`` at the cap.
2. Post-first-write read-only churn counts; one progress note is appended
   at the nudge threshold, and the hook terminates the window with
   ``WriterNoProgress`` at the cap.
3. The raise happens in a NODE (pre-model hook), not in a tool — a tool
   raise is fed back as an error message by the react loop; a node raise
   unwinds the invocation (GraphRecursionError precedent). Pin the
   unwinding against the REAL create_react_agent graph.
4. Both termination classes are deliberately ABSENT from the window-death
   classifiers: no strike penalty (the window did useful work before the
   loop; clamping the NEXT window to the fail-fast base would punish a
   healthy repair), and draft-protection hands the on-disk draft to the
   tester — job 688's proven PASS path.
"""

from __future__ import annotations

import importlib
import os
import sys
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

fs = importlib.import_module("agents.tools.filesystem_tools")  # noqa: E402
subagents = importlib.import_module("agents.subagents")  # noqa: E402

# The exact literal the two stub sites emit (subagents._stub_args,
# draft_context._Elision shares the prefix).
MARKER_TEXT = (
    "SYSTEM MARKER — never write this text into any file. "
    "[elided 1234 chars — the file is on disk; read_file it if you need it]"
)


def _tools(root) -> dict:
    tools = fs.get_filesystem_tools(project_root=str(root), syntax_gate=True)
    return {t.name: t.func for t in tools}


@pytest.fixture(autouse=True)
def _fresh_breakers():
    """Breaker dict is module state (same exposure the wave-60 gate-0
    streak accepts); every test starts clean."""
    fs.reset_writer_loop_breakers()
    yield
    fs.reset_writer_loop_breakers()


def _seed_file(root, name: str = "scratch.py", body: str = "X = 1\n") -> str:
    d = Path(root) / "workspace" / "w68"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(body, encoding="utf-8")
    return str(p)


class TestMarkerArgRejection:
    def test_first_marker_arg_edit_names_the_mechanism(self, tmp_path):
        """The 688 fuel: 'old_string not found' gives the model no reason to
        stop. The rejection must NAME the elision marker and the way out."""
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        out = edit(path=path, old_string=MARKER_TEXT, new_string="X = 2")
        assert "NOT applied" in out
        assert "HISTORY-ELISION" in out or "history-elision" in out.lower(), (
            f"the rejection must explain the marker mechanism, got: {out[:200]}"
        )
        assert "read_file" in out, "the rejection must name the way out"
        body = Path(path).read_text(encoding="utf-8")
        assert body == "X = 1\n", "a marker-arg edit must not touch the file"

    def test_rejections_escalate_with_count(self, tmp_path):
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        first = edit(path=path, old_string=MARKER_TEXT, new_string="y")
        second = edit(path=path, old_string=MARKER_TEXT, new_string="y")
        assert "#2" in second
        assert "#2" not in first
        assert fs.writer_loop_breaker_state()["marker_streak"] == 2

    def test_successful_edit_resets_marker_streak(self, tmp_path):
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        edit(path=path, old_string=MARKER_TEXT, new_string="y")
        out = edit(path=path, old_string="X = 1", new_string="X = 2")
        assert out.startswith("Successfully replaced")
        assert fs.writer_loop_breaker_state()["marker_streak"] == 0

    def test_marker_in_write_content_rejected(self, tmp_path):
        """The 632 class pre-empted: the marker must never land in a file —
        a comment-form marker compiles clean and slides past every gate."""
        write = _tools(tmp_path)["write_file"]
        path = _seed_file(tmp_path)
        out = write(path=path, content=f"# preamble\n{MARKER_TEXT}\nX = 2\n")
        assert "NOT applied" in out
        assert "HISTORY-ELISION" in out or "history-elision" in out.lower()
        assert MARKER_TEXT not in Path(path).read_text(encoding="utf-8"), (
            "the marker must never reach disk"
        )

    def test_new_string_marker_also_rejected(self, tmp_path):
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        out = edit(path=path, old_string="X = 1", new_string=MARKER_TEXT)
        assert "NOT applied" in out
        assert Path(path).read_text(encoding="utf-8") == "X = 1\n"


class TestNoProgressBreaker:
    def test_reads_before_first_write_do_not_arm(self, tmp_path):
        """A cold-start writer legitimately reads a lot before its first
        write — the 687 class is POST-write churn. Pre-write reads count
        nothing on the POST-write counter; [w6h W3 Fix B] they populate the
        separate pre-write counter instead (its own nudge/cap owns the
        whole-window churn case, 695 W4/W5)."""
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path)
        for _ in range(60):
            read(path=path)
        st = fs.writer_loop_breaker_state()
        assert st["no_progress_calls"] == 0
        assert st["has_written"] is False
        assert st["pre_write_calls"] == 60

    def test_write_arms_and_reads_count(self, tmp_path):
        write = _tools(tmp_path)["write_file"]
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path)
        write(path=path, content="X = 2\n")
        read(path=path)
        st = fs.writer_loop_breaker_state()
        assert st["has_written"] is True
        assert st["no_progress_calls"] == 1

    def test_nudge_fires_once_at_threshold(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WRITER_NO_PROGRESS_NUDGE", "3")
        write = _tools(tmp_path)["write_file"]
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path)
        write(path=path, content="X = 2\n")
        read(path=path)
        read(path=path)
        third = read(path=path)
        assert "[SYSTEM] Progress note" in third, (
            "the nudge must ride the tool result the model reads"
        )
        assert "WriterNoProgress" in third
        fourth = read(path=path)
        assert fourth.count("[SYSTEM] Progress note") == 0, (
            "the nudge is one-time per churn streak"
        )

    def test_successful_write_resets_counter_and_nudge(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WRITER_NO_PROGRESS_NUDGE", "2")
        write = _tools(tmp_path)["write_file"]
        read = _tools(tmp_path)["read_file"]
        path = _seed_file(tmp_path)
        write(path=path, content="X = 2\n")
        read(path=path)
        read(path=path)
        write(path=path, content="X = 3\n")
        st = fs.writer_loop_breaker_state()
        assert st["no_progress_calls"] == 0
        assert st["nudged"] is False, (
            "a write proves the model CAN act — a second churn earns a second nudge"
        )

    def test_search_tools_count_too(self, tmp_path):
        write = _tools(tmp_path)["write_file"]
        search = _tools(tmp_path)["search_content"]
        path = _seed_file(tmp_path)
        write(path=path, content="X = 2\n")
        search(pattern="X", path=str(Path(path).parent))
        assert fs.writer_loop_breaker_state()["no_progress_calls"] == 1


class TestBreakerCaps:
    def test_marker_cap_raises_writer_marker_trap(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WRITER_MARKER_TRAP_MAX", "2")
        edit = _tools(tmp_path)["edit_file"]
        path = _seed_file(tmp_path)
        edit(path=path, old_string=MARKER_TEXT, new_string="y")
        edit(path=path, old_string=MARKER_TEXT, new_string="y")
        with pytest.raises(fs.WriterMarkerTrap):
            fs.check_writer_loop_breakers()

    def test_no_progress_cap_raises_writer_no_progress(self, monkeypatch):
        monkeypatch.setenv("WRITER_NO_PROGRESS_MAX", "5")
        fs._WRITER_LOOP_BREAKERS["has_written"] = True
        fs._WRITER_LOOP_BREAKERS["no_progress_calls"] = 5
        with pytest.raises(fs.WriterNoProgress):
            fs.check_writer_loop_breakers()

    def test_below_caps_passes_silently(self):
        fs._WRITER_LOOP_BREAKERS["has_written"] = True
        fs._WRITER_LOOP_BREAKERS["no_progress_calls"] = 1
        fs._WRITER_LOOP_BREAKERS["marker_streak"] = 1
        assert fs.check_writer_loop_breakers() is None

    def test_termination_classes_are_not_window_deaths(self):
        """The classification pin: a controlled, salvaged termination must
        NOT count as a window-hang strike (that would clamp the NEXT
        window to the fail-fast base) and must NOT read as a recursion
        death. Draft-protection's proceed-to-test path is the salvage."""
        from agents.graph import _writer_recursion_death, _writer_window_death

        for cls in (fs.WriterMarkerTrap, fs.WriterNoProgress):
            exc = cls("loop-breaker terminated the window")
            assert not _writer_recursion_death(str(exc), type(exc).__name__)
            assert not _writer_window_death(str(exc), type(exc).__name__)


class TestWriterHookWiring:
    def test_reset_at_create_code_writer(self, monkeypatch):
        """Window-start hygiene beside the gate-0 streak reset: a terminal
        streak from one seam must never arm the breaker on the next
        seam's first turns."""
        fs._WRITER_LOOP_BREAKERS["marker_streak"] = 99
        fs._WRITER_LOOP_BREAKERS["no_progress_calls"] = 99
        fs._WRITER_LOOP_BREAKERS["has_written"] = True
        fs._WRITER_LOOP_BREAKERS["rejected_edit_streak"] = 99
        fs._WRITER_LOOP_BREAKERS["pre_write_calls"] = 99
        monkeypatch.setattr(subagents, "_build_agent", lambda *a, **k: object())
        subagents.create_code_writer(site_slug="w68")
        assert fs.writer_loop_breaker_state() == {
            "marker_streak": 0,
            "no_progress_calls": 0,
            "has_written": False,
            "nudged": False,
            "rejected_edit_streak": 0,
            "last_rejected_edit_hash": "",
            "pre_write_calls": 0,
            "pre_write_nudged": False,
            # [wave-71 W2] first-draft template-read guard keys — a bare
            # create_code_writer() call is embed_kind None → draft → ungated.
            "template_read_gate": False,
            "template_read_calls": 0,
            "template_read_nudged": False,
        }

    def test_guarded_hook_raises_breaker_class(self):
        """The composed writer hook must raise BEFORE the inner hook runs —
        the raise is what unwinds the invocation."""
        inner = lambda state: {"llm_input_messages": []}  # noqa: E731
        hook = subagents._writer_loop_guarded_hook(inner)
        fs._WRITER_LOOP_BREAKERS["marker_streak"] = 99
        with pytest.raises(fs.WriterMarkerTrap):
            hook({"messages": []})

    def test_guarded_hook_passes_through_below_caps(self):
        inner = lambda state: {"llm_input_messages": ["kept"]}  # noqa: E731
        hook = subagents._writer_loop_guarded_hook(inner)
        assert hook({"messages": []}) == {"llm_input_messages": ["kept"]}

    def test_writer_build_wires_the_guarded_hook(self, monkeypatch):
        """The wiring pin: the code-writer arm of _build_agent passes the
        guarded hook as pre_model_hook; a non-writer arm does not."""
        captured = {}

        def _fake_create_react_agent(llm, tools=None, prompt=None, pre_model_hook=None):
            captured["pre_model_hook"] = pre_model_hook
            return object()

        monkeypatch.setattr(subagents, "create_react_agent", _fake_create_react_agent)
        monkeypatch.setattr(
            subagents, "resolve_agent_model", lambda stem: ("env-model", "env")
        )
        monkeypatch.setattr(subagents, "get_llm", lambda **kw: object(), raising=False)
        monkeypatch.setattr(
            subagents, "get_main_llm", lambda *a, **kw: object(), raising=False
        )
        subagents._build_agent("code_writer", site_slug="w68", template_code="")
        hook = captured["pre_model_hook"]
        assert hook is not None
        fs._WRITER_LOOP_BREAKERS["marker_streak"] = 99
        with pytest.raises(fs.WriterMarkerTrap):
            hook({"messages": []})

    def test_non_writer_build_keeps_plain_hook(self, monkeypatch):
        captured = {}

        def _fake_create_react_agent(llm, tools=None, prompt=None, pre_model_hook=None):
            captured["pre_model_hook"] = pre_model_hook
            return object()

        monkeypatch.setattr(subagents, "create_react_agent", _fake_create_react_agent)
        monkeypatch.setattr(
            subagents, "resolve_agent_model", lambda stem: ("env-model", "env")
        )
        monkeypatch.setattr(
            subagents, "get_main_llm", lambda *a, **kw: object(), raising=False
        )
        subagents._build_agent("cleanup", site_slug="w68")
        fs._WRITER_LOOP_BREAKERS["marker_streak"] = 99
        try:
            captured["pre_model_hook"]({"messages": []})
        except fs.WriterMarkerTrap:
            pytest.fail("a non-writer agent must not carry the breaker hook")


class TestReactLoopUnwinding:
    def test_hook_raise_unwinds_a_real_react_graph(self):
        """THE load-bearing assumption: a pre-model hook raise propagates
        out of the compiled graph (the GraphRecursionError precedent) —
        it is NOT swallowed and fed back like a tool error. If langgraph
        ever changes this, the breakers degrade to rejection-text-only
        and this pin must force a redesign."""
        from langchain_core.language_models.fake_chat_models import (
            FakeListChatModel,
        )
        from langchain_core.messages import HumanMessage
        from langgraph.prebuilt import create_react_agent

        def _raising_hook(state):
            raise fs.WriterMarkerTrap("loop-breaker terminated the window")

        agent = create_react_agent(
            FakeListChatModel(responses=[]),
            tools=[],
            prompt="test",
            pre_model_hook=_raising_hook,
        )
        with pytest.raises(fs.WriterMarkerTrap):
            agent.invoke({"messages": [HumanMessage("hi")]}, {"recursion_limit": 10})


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
