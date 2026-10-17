"""[wave-67 L3] Zombie budget accounting — the zombie gets nothing, cap-2
means 2, and the abandoned thread is joined.

1307 (lyko): W1 died to a false INVOKE-TIMEOUT and leaked a zombie whose
in-flight run_scraper consumed the draft-run cap ("2 allowed, 3 used") — the
LIVE writer lost self-test and the import crash was first found by the
tester. 1367: the same shape ate the finisher's draft-run budget, which
finalized statically (edit untested). Two contracts close the class:

1. A CANCELLED invocation's tool calls are refused BEFORE the cap counter —
   the wave-24 latch takes precedence and the zombie consumes zero budget
   (pins existing behavior; the cap-2 live contract is pinned in
   test_field_map_summarizer.T1.4).
2. The abandon arm joins the abandoned thread via a bounded DAEMON REAPER
   (never inline — an inline join circularly waits on a zombie that cannot
   die until the pipeline moves on), reaping it when the latch kills it at
   its next tool boundary and warning loudly when the grace is outlived.
   [new behavior]
"""
from __future__ import annotations

import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402


@pytest.fixture
def writer_run_scraper():
    """The real code_writer run_scraper tool — guards, cap closure, latch —
    as `_build_agent` assembles it, against nonexistent scraper paths so the
    calls fail fast without a browser service."""
    from agents.subagents import (
        _apply_guards,
        _get_tools_sync,
        _install_invocation_cancellation,
    )

    _install_invocation_cancellation()
    tools = _apply_guards(
        _get_tools_sync("code_writer", workspace_scope="w67-l3-test"),
        "code_writer",
    )
    rs = [t for t in tools if getattr(t, "name", "") == "run_scraper"][0]

    from agents.tools.context import reset_invocation_latches

    reset_invocation_latches()
    yield rs
    reset_invocation_latches()


class TestZombieBudgetPrecedence:
    def test_cancelled_invocation_run_scraper_is_refused(self, writer_run_scraper):
        """The wave-24 latch refuses a cancelled invocation's run_scraper —
        the zombie cannot even reach the cap counter."""
        from agents.tools import context as ctx

        tok = ctx.stamp_invocation(ctx.new_invocation_id())
        ctx.mark_invocation_cancelled(
            "code_writer", invocation_id=ctx._current_invocation_id.get()
        )
        try:
            with pytest.raises(RuntimeError, match="invocation-cancelled"):
                writer_run_scraper.invoke(
                    {"scraper_path": "workspace/x/scraper_draft.py", "cli_args": ""}
                )
        finally:
            ctx.unstamp_invocation(tok)

    def test_zombie_refusals_consume_zero_of_the_cap(self, writer_run_scraper):
        """1307 s209 inverted into a contract: after the latch fires, the
        zombie's calls are refused WITHOUT touching the draft-run counter —
        the next live window still gets its full 2 draft runs (cap-2 means
        2 usable, not 2 minus whatever the zombie stole)."""
        from agents.tools import context as ctx

        ztok = ctx.stamp_invocation(ctx.new_invocation_id())
        ctx.mark_invocation_cancelled("code_writer", invocation_id=ctx._current_invocation_id.get())
        for _ in range(3):
            with pytest.raises(RuntimeError, match="invocation-cancelled"):
                writer_run_scraper.invoke(
                    {"scraper_path": "workspace/x/scraper_draft.py", "cli_args": ""}
                )
        ctx.unstamp_invocation(ztok)

        ltok = ctx.stamp_invocation(ctx.new_invocation_id())
        try:
            for _ in range(2):
                out = writer_run_scraper.invoke(
                    {"scraper_path": "workspace/x/scraper_draft.py", "cli_args": ""}
                )
                assert "cap reached" not in str(out), (
                    "live window starts with a full cap of 2"
                )
            out3 = writer_run_scraper.invoke(
                {"scraper_path": "workspace/x/scraper_draft.py", "cli_args": ""}
            )
            assert "cap reached" in str(out3), (
                "the live window must hit the cap on its own 3rd call — "
                "the zombie's refusals must not have consumed any"
            )
        finally:
            ctx.unstamp_invocation(ltok)


class TestAbandonReaper:
    """The abandon arm joins the zombie via a bounded DAEMON REAPER, never
    inline — an inline join circularly waits on a zombie that cannot die
    until the pipeline moves on (the next window needs the return)."""

    def _invoke(self, agent, timeout=0.2):
        from agents.graph import _invoke_agent_with_timeout

        return _invoke_agent_with_timeout(
            agent,
            [{"role": "user", "content": "go"}],
            {"configurable": {}},
            "code_writer",
            1,
            timeout=timeout,
            allow_activity_extension=False,
        )

    def test_abandon_returns_without_blocking_on_the_zombie(self, monkeypatch):
        """Even with a huge grace, the abandon path must return at the base
        window — the reaper waits, the pipeline does not."""
        import agents.graph as g

        monkeypatch.setattr(g, "_ZOMBIE_JOIN_GRACE_S", 60.0)

        class Stuck:
            def invoke(self, inp, cfg=None):
                time.sleep(3)

        t0 = time.monotonic()
        res = self._invoke(Stuck(), timeout=0.2)
        elapsed = time.monotonic() - t0
        assert res.get("_error_class") == "WallClockTimeout"
        assert elapsed < 2.0, (
            f"abandon arm blocked {elapsed:.1f}s — the join must be a reaper, "
            "never inline"
        )

    def test_reaper_warns_when_zombie_outlives_grace(self, monkeypatch, caplog):
        """A zombie that outlives the grace is said so loudly — the warning
        proves a join with THAT grace ran."""
        import logging

        import agents.graph as g

        monkeypatch.setattr(g, "_ZOMBIE_JOIN_GRACE_S", 0.1)

        class Stuck:
            def invoke(self, inp, cfg=None):
                time.sleep(1.0)

        with caplog.at_level(logging.WARNING, logger="webapp.agents.graph"):
            res = self._invoke(Stuck(), timeout=0.2)
        assert res.get("_error_class") == "WallClockTimeout"

        deadline = time.monotonic() + 3
        warned = False
        while time.monotonic() < deadline and not warned:
            warned = any(
                "outlived" in rec.getMessage()
                for rec in caplog.records
            )
            if not warned:
                time.sleep(0.05)
        assert warned, "the reaper must warn when the zombie outlives the grace"

    def test_reaper_silent_when_zombie_dies_within_grace(self, monkeypatch, caplog):
        """A zombie that dies inside the grace is reaped quietly — no false
        alarm (the warning is the operator signal for a REAL leak)."""
        import logging

        import agents.graph as g

        monkeypatch.setattr(g, "_ZOMBIE_JOIN_GRACE_S", 5.0)
        done = threading.Event()

        class SlowAgent:
            def invoke(self, inp, cfg=None):
                time.sleep(0.3)
                done.set()
                return {"messages": ["late"]}

        with caplog.at_level(logging.WARNING, logger="webapp.agents.graph"):
            res = self._invoke(SlowAgent(), timeout=0.2)
        assert res.get("_error_class") == "WallClockTimeout"
        assert done.wait(timeout=3), "zombie should have finished on its own"
        time.sleep(0.2)  # let the reaper observe the exit
        assert not any(
            "outlived" in rec.getMessage() for rec in caplog.records
        ), "a zombie that died within the grace must not warn"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
