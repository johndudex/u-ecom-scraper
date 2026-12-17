"""[wave-95 inner checkpoint-diet] The inner-agent checkpoint strip.

Context (changelog-review pilot #1, owner-approved): langgraph lends
the PARENT graph's checkpointer to every subgraph through the task config's
``configurable`` (``pregel/_algo.py`` injects ``__pregel_checkpointer``;
``pregel/main.py:873 _resolve_checkpointer`` prefers the lent key over
``self.checkpointer`` — line cites re-verified in-tree on 1.3.4 at wave-96 P4,
previously 1.2.24:853). Our react agents compile with ``checkpointer=None``
(subagents.py), so the lent key is the ONLY thing making every inner
recursion step a checkpointed superstep — measured: job-706 = 620MB of
checkpoint_blobs, 99% in ``code_writer:*`` namespaces (the cumulative inner
message history re-serialized per step = the quadratic).

The fix: ``_agent_config`` rebuilds ``agent_cfg["configurable"]`` as a NEW
dict without ``__pregel_checkpointer``. Inner agents then run checkpoint-free
(``_resolve_checkpointer`` falls back to their compiled None); the outer
graph keeps its own checkpointer (resume/approvals untouched — every resume
read uses the OUTER ``LangGraphService.get_config`` shape).

Pins under test:
1. Exactly ONE key is stripped. ``checkpoint_ns`` is a REQUIRED dict index
   (``_loop.py:396/436`` scratchpad subgraph-counter, ``_retry.py:627`` —
   cites re-verified on 1.3.4 at wave-96 P4; were 383/639 on 1.2.24) — an
   over-strip would KeyError. ``__pregel_task_id``/``__pregel_scratchpad``
   are prefixed but LOAD-BEARING: ``_loop.py:376`` derives ``is_nested``
   from ``__pregel_task_id`` PRESENCE (ns-reset, exit-delta and
   interrupt-suppression paths consult it) — a ``startswith("__pregel_")``
   "cleanup" strip silently flips behavior, so BOTH key families are pinned
   as survivors.
2. The parent's configurable dict is NEVER mutated in place (the shallow
   ``{**config}`` copy shares it with the outer graph — the outer graph
   needs its checkpointer for its own supersteps + resume).
3. ``recursion_limit`` + ``_ToolCallLogger`` + ``CircuitBreakerCallback``
   attachment survive untouched (the replacement observability: SessionLog
   tool-calls, [MODEL] rows, [LLM-CACHE] lines).
4. WELD: ``task_deadline`` rides the SAME configurable dict and feeds
   ``_writer_post_death_timeout`` / ``_effective_timeout`` (graph.py:3114/
   :4036/:10442). The readers are welded to ``_agent_config``'s REAL output
   here — every pre-existing reader test hand-builds its config.
5. END-TO-END on a real mini parent graph + create_react_agent: the strip
   yields ZERO namespaced inner checkpoint rows while the parent keeps its
   outer rows; the TWIN CONTROL (raw config, no ``_agent_config``) proves
   the detector sees the mechanism — if a future langgraph stops lending
   checkpointers, the control fails and flags this suite for revisit.
"""

from __future__ import annotations

import importlib
import os
import sys
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

graph_mod = importlib.import_module("agents.graph")

# Literal witnesses — langgraph 1.2.24 _internal/_constants.py: only
# CONFIG_KEY_CHECKPOINTER is prefixed; checkpoint_map/id/ns are UNPREFIXED.
_PREGEL_CHECKPOINTER_KEY = "__pregel_checkpointer"

# [B1] prefixed-family survivors (behaviorally load-bearing, see docstring).
_PREFIXED_SURVIVORS = ("__pregel_task_id", "__pregel_scratchpad")
_UNPREFIXED_SURVIVORS = ("checkpoint_ns", "checkpoint_id", "checkpoint_map")
_APP_SURVIVORS = ("thread_id", "task_deadline")


def _seeded_config() -> dict:
    """The node-received shape: outer thread identity + langgraph-injected
    bookkeeping + the app keys that ride the same dict."""
    return {
        "configurable": {
            "thread_id": "job-1",
            _PREGEL_CHECKPOINTER_KEY: object(),
            "checkpoint_map": {"": "cpid"},
            "checkpoint_id": None,
            "checkpoint_ns": "code_writer:abc",
            "__pregel_task_id": "tid",
            "__pregel_scratchpad": object(),
            "task_deadline": 123.0,
        },
        "metadata": {"job_id": 42},
    }


class TestInnerConfigStrip:
    def test_a_strips_pregel_checkpointer_only(self):
        out = graph_mod._agent_config(_seeded_config(), "code_writer")
        cfg = out["configurable"]
        assert _PREGEL_CHECKPOINTER_KEY not in cfg
        for k in _UNPREFIXED_SURVIVORS + _APP_SURVIVORS + _PREFIXED_SURVIVORS:
            assert k in cfg, f"survivor stripped: {k}"

    def test_b_input_configurable_not_mutated(self):
        orig = _seeded_config()
        snapshot = dict(orig["configurable"])
        out = graph_mod._agent_config(orig, "code_writer")
        # The shallow {**config} copy SHARES the configurable dict with the
        # outer graph: the rebuild must be a NEW dict, never in-place.
        assert orig["configurable"] == snapshot
        assert out["configurable"] is not orig["configurable"]

    def test_b2_no_configurable_key_is_defensive(self):
        out = graph_mod._agent_config({"metadata": {"job_id": 1}}, "code_writer")
        # No fabrication: a missing configurable stays missing (langgraph's
        # ensure_config creates one at invoke time).
        assert "configurable" not in out

    def test_c_recursion_limit_still_set(self):
        out = graph_mod._agent_config(
            {"configurable": {"thread_id": "j"}}, "code_writer"
        )
        assert out["recursion_limit"] == graph_mod.AGENT_RECURSION_MAP["code_writer"]
        out2 = graph_mod._agent_config(
            {"configurable": {"thread_id": "j"}}, "no_such_agent_name"
        )
        assert out2["recursion_limit"] == graph_mod.AGENT_RECURSION_LIMIT

    def test_d_callbacks_still_attached_with_job_id(self):
        from agents.llm_breaker import CircuitBreakerCallback

        out = graph_mod._agent_config(_seeded_config(), "code_writer")
        cbs = out.get("callbacks") or []
        tcl = [c for c in cbs if isinstance(c, graph_mod._ToolCallLogger)]
        brk = [c for c in cbs if isinstance(c, CircuitBreakerCallback)]
        assert len(tcl) == 1 and len(brk) == 1
        # job_id absent -> callbacks key untouched (no fabrication).
        out2 = graph_mod._agent_config(
            {"configurable": {"thread_id": "j"}}, "code_writer"
        )
        assert "callbacks" not in out2

    def test_e_strip_is_idempotent_on_second_call(self):
        out = graph_mod._agent_config(_seeded_config(), "code_writer")
        again = graph_mod._agent_config(out, "code_writer")
        assert _PREGEL_CHECKPOINTER_KEY not in again["configurable"]
        assert again["recursion_limit"] == out["recursion_limit"]

    def test_f_task_deadline_weld_reader_against_real_agent_config(self):
        """D1 WELD: the CONSUMERS see the deadline through _agent_config's
        real output (every legacy reader test hand-builds its config, so a
        producer-only pin would let a value-shape change silently un-clamp
        every writer window). task_deadline = now+1500 puts remaining
        (1500 - JOB_BUDGET_FINALIZE_MARGIN 360 = 1140) strictly between
        TESTER_WINDOW_FLOOR_S (900) and the default writer base (900 via
        AGENT_INVOKE_TIMEOUT... base is 900, remaining-floor = 240): the
        post-death clamp bites at 240 != base 900, proving the deadline
        FLOWED — a stripped/deadline-shaped-away copy would return base."""
        cfg = {
            "configurable": {
                "thread_id": "job-1",
                _PREGEL_CHECKPOINTER_KEY: object(),
                "task_deadline": time.time() + 1500.0,
            },
            "metadata": {"job_id": 42},
        }
        out = graph_mod._agent_config(cfg, "code_writer")
        state = {"writer_wall_clock_timeouts": 1}
        base = graph_mod._writer_post_death_timeout(state, {"configurable": {}})
        clamped = graph_mod._writer_post_death_timeout(state, out)
        assert clamped != base  # the deadline flowed through the copy
        assert 0 < clamped <= base
        eff, reason = graph_mod._effective_timeout(
            1800.0, out["configurable"]["task_deadline"], time.time(), reserve_s=60.0
        )
        assert eff < 1800.0
        assert reason  # a NAMED clamp, not a silent shrink


class TestInnerCheckpointDietEndToEnd:
    @staticmethod
    def _run(use_agent_config: bool):
        """Parent graph (MemorySaver checkpointer) whose node invokes a real
        create_react_agent either through _agent_config (the wave's fix) or
        the RAW node config (the control)."""
        from langchain_core.language_models.fake_chat_models import (
            FakeListChatModel,
        )
        from langchain_core.messages import HumanMessage
        from langchain_core.runnables import RunnableConfig
        from langgraph.checkpoint.memory import MemorySaver
        from langgraph.graph import END, START, MessagesState, StateGraph
        from langgraph.prebuilt import create_react_agent

        inner = create_react_agent(FakeListChatModel(responses=["ok"]), tools=[])
        saver = MemorySaver()

        def inner_caller(state: MessagesState, config: RunnableConfig):
            cfg = (
                graph_mod._agent_config(config, "code_writer")
                if use_agent_config
                else config
            )
            result = inner.invoke({"messages": [HumanMessage("hi")]}, cfg)
            # MUST unwrap: returning the inner state dict wholesale makes
            # add_messages raise a Message-coercion ValueError.
            return {"messages": result["messages"]}

        g = StateGraph(MessagesState)
        g.add_node("inner_caller", inner_caller)
        g.add_edge(START, "inner_caller")
        g.add_edge("inner_caller", END)
        app = g.compile(checkpointer=saver)
        app.invoke(
            {"messages": [HumanMessage("seed")]},
            {
                "configurable": {"thread_id": f"t-{uuid.uuid4().hex}"},
                "recursion_limit": 20,
            },
        )
        cps = list(saver.list(None))
        inner_rows = [
            c for c in cps if c.config["configurable"].get("checkpoint_ns")
        ]
        outer_rows = [
            c for c in cps if not c.config["configurable"].get("checkpoint_ns")
        ]
        return inner_rows, outer_rows

    def test_inner_react_agent_writes_zero_namespaced_checkpoints(self):
        inner_rows, outer_rows = self._run(use_agent_config=True)
        assert inner_rows == []
        # The over-strip guard: parent checkpointing must stay ALIVE.
        assert len(outer_rows) >= 1

    def test_control_raw_config_namespaced_entries_appear(self):
        """TWIN CONTROL: proves the detector sees the lending mechanism.
        Passes pre- AND post-fix; if a future langgraph stops lending
        checkpointers through configurable, this fails and flags the suite."""
        inner_rows, _outer_rows = self._run(use_agent_config=False)
        assert len(inner_rows) >= 1
        assert all(
            str(c.config["configurable"]["checkpoint_ns"]).startswith(
                "inner_caller"
            )
            for c in inner_rows
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
