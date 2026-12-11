"""[wave-69 Phase 1] Prefix stability of the pre-model hook.

The two RCA cache-breakers this pins the fix for:

- **F1 (step-2 floor overflow / non-convergence)**: when the newest-6 hard
  floor exceeds the char budget, the hook ships MORE than the budget every
  turn (prod: totals pinned 182,333/191,380/190,150 vs cap 180,000) — and
  step-2's oldest-drop fires ~every turn, re-breaking the provider prefix
  at history index 0 each time. Fix: budget-bound PAIR-COMPLETE cascade
  (k=6..2) with ``_hard_cap_into`` (caps args AND content) so the output
  ALWAYS fits, plus a forward-only cut (a closure-level floor index that
  can never move backward).
- **F2 (wave-58 retroactive stubbing with id-less clones)**: every stubbed
  turn rode the request twice — the original AND the clone — because the
  clone lost ``id`` and langgraph's ``add_messages`` appends id-less
  messages as duplicates. Fix: persist ONLY arg-stub clones back into
  state via ``{'messages': [...]}`` (live-verified: updates-by-ID in
  place, position preserved), clones carry the original ``id`` + FULL
  field set (usage_metadata, additional_kwargs, response_metadata,
  tool_calls). Each message changes bytes EXACTLY ONCE (the stub), then
  never again.

Also: model-aware cap scoping — ``LLM_TRUNCATION_MAX_CHARS_DEEPSEEK``
(default 1,200,000 chars) applies ONLY when (writer lane) AND (effective
model id contains ``deepseek``); everyone else keeps legacy 180K. Env
rollback collapses the deepseek cap to legacy. Kill-switch
``LLM_TRUNCATION_MODE='off'`` returns the input verbatim.

Under the deepseek cap, step-2's oldest-drop ~never fires — the writer
window grows append-only and every turn after the first is a cache hit.
"""

from __future__ import annotations

import importlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.test import override_settings  # noqa: E402
from langchain_core.messages import (  # noqa: E402
    AIMessage,
    HumanMessage,
    ToolMessage,
)

subagents = importlib.import_module("agents.subagents")  # noqa: E402

DS_ID = "deepseek/deepseek-v4.1-flash-1017"
LEGACY_MAX = 180_000


# ── helpers ───────────────────────────────────────────────────────────────


def _render(m) -> str:
    """Byte surrogate for what the provider sees in one message."""
    return json.dumps(
        {
            "id": getattr(m, "id", None),
            "type": getattr(m, "type", None),
            "content": m.content if hasattr(m, "content") else None,
            "tool_calls": getattr(m, "tool_calls", None) or [],
        },
        sort_keys=True,
        default=str,
    )


def _kept(out: dict) -> list:
    return out["llm_input_messages"]


def _total(out) -> int:
    msgs = out if isinstance(out, list) else _kept(out)
    return sum(
        (len(str(m.content)) if hasattr(m, "content") else 0)
        + len(str(getattr(m, "tool_calls", None) or ""))
        for m in msgs
    )


def _seed(chars: int = 1_000) -> HumanMessage:
    return HumanMessage(content="s" * chars, id="seed")


def _opener(mid: str, arg_chars: int = 5_000, content: str = "") -> AIMessage:
    return AIMessage(
        content=content,
        id=mid,
        tool_calls=[
            {
                "name": "write_file",
                "args": {"path": "d.py", "content": "A" * arg_chars},
                "id": f"call_{mid}",
                "type": "tool_call",
            }
        ],
    )


def _tool(mid: str, chars: int = 1_000) -> ToolMessage:
    return ToolMessage(
        content="r" * chars, tool_call_id=f"call_{mid}", id=f"tool_{mid}"
    )


def _hook(model_id: str = "", writer_lane: bool = False, embed: int = 0):
    return subagents._make_pre_model_hook(
        embed, model_id=model_id, writer_lane=writer_lane
    )


def _budget_input(pairs: int, arg_chars: int = 5_000, tool_chars: int = 1_000):
    """seed + `pairs` (opener, tool) pairs — ids opener_i/tool_i, oldest first."""
    msgs = [_seed()]
    for i in range(pairs):
        msgs.append(_opener(f"m{i}", arg_chars))
        msgs.append(_tool(f"m{i}", tool_chars))
    return msgs


# ── signature + cap scoping ───────────────────────────────────────────────


def test_factory_takes_model_identity_and_lane():
    h = _hook(model_id=DS_ID, writer_lane=True)
    assert callable(h)


def test_deepseek_writer_keeps_window_legacy_would_drop():
    """210K of messages: under the 1.2M deepseek writer cap NOTHING drops;
    the same input on a legacy-cap hook (glm writer / non-writer) truncates."""
    msgs = _budget_input(pairs=30, arg_chars=5_000, tool_chars=1_000)  # ~210K

    ds_out = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})
    assert _total(ds_out) <= 1_200_000
    # nothing dropped, nothing rewritten: ids preserved, order preserved
    assert [m.id for m in _kept(ds_out)] == [m.id for m in msgs]

    glm_out = _hook(model_id="litellm/openrouter/z-ai/glm-5.3-flash", writer_lane=True)(
        {"messages": list(msgs)}
    )
    assert _total(glm_out) <= LEGACY_MAX + 5_000  # + slop for stub markers

    nonw_out = _hook(model_id=DS_ID, writer_lane=False)({"messages": list(msgs)})
    assert _total(nonw_out) <= LEGACY_MAX + 5_000


def test_env_rollback_collapses_deepseek_cap():
    msgs = _budget_input(pairs=30, arg_chars=5_000, tool_chars=1_000)
    with override_settings(LLM_TRUNCATION_MAX_CHARS_DEEPSEEK=LEGACY_MAX):
        out = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})
    assert _total(out) <= LEGACY_MAX + 5_000


# ── F1: convergence (the non-convergence repro) ───────────────────────────


def test_step2_output_always_fits_budget():
    """8 pairs × (40K arg + 30K tool): the newest-6 floor kept 3 openers
    (40K args each) + 3 tools → 192K > the 180K budget. The cascade must
    hard-cap the openers into the budget instead."""
    msgs = _budget_input(pairs=8, arg_chars=40_000, tool_chars=30_000)
    out = _hook(model_id=DS_ID, writer_lane=False)({"messages": list(msgs)})
    assert _total(out) <= LEGACY_MAX, (
        f"step-2 shipped {_total(out)} chars over the {LEGACY_MAX} budget — "
        "the non-convergence class"
    )


def test_cascade_keeps_at_least_two_pair_complete():
    """Even under an absurd budget the kept window is ≥2 pair-complete
    messages (k=6..2 cascade), never the old floor-6 overflow."""
    msgs = _budget_input(pairs=4, arg_chars=40_000, tool_chars=24_000)
    with override_settings(LLM_TRUNCATION_MAX_CHARS=50_000):
        out = _hook(model_id=DS_ID, writer_lane=False)({"messages": list(msgs)})
    kept = _kept(out)
    assert _total(out) <= 50_000
    openers = [m for m in kept if getattr(m, "tool_calls", None)]
    tools = [m for m in kept if getattr(m, "tool_call_id", None)]
    assert len(openers) >= 2
    assert len(tools) >= 2


def test_no_orphan_tool_messages_at_cut_boundary():
    """The budget walk must never keep a ToolMessage whose opener was cut."""
    msgs = [
        _seed(),
        _opener("m0", 60_000),
        _tool("m0", 50_000),
        _opener("m1", 60_000),
        _tool("m1", 50_000),
    ]
    out = _hook(model_id=DS_ID, writer_lane=False)({"messages": list(msgs)})
    kept_ids = {m.id for m in _kept(out)}
    for m in _kept(out):
        tcid = getattr(m, "tool_call_id", None)
        if tcid:
            opener_id = tcid[len("call_"):]
            assert opener_id in kept_ids, (
                f"orphan ToolMessage {m.id}: opener {opener_id} was cut"
            )


def test_capped_openers_carry_the_stub_marker():
    """Cascade hard-cap of args uses the wave-58 SYSTEM MARKER (self-identifying,
    never written to files) — the writer has a machine-readable way out."""
    msgs = _budget_input(pairs=8, arg_chars=40_000, tool_chars=30_000)
    out = _hook(model_id=DS_ID, writer_lane=False)({"messages": list(msgs)})
    body = json.dumps([_render(m) for m in _kept(out)])
    assert "SYSTEM MARKER" in body


# ── F2: exactly-once stubbing, persisted in place ─────────────────────────


def _history_three_ages():
    """seed + old big opener (m0) + newer big opener (m1): m0 is past the
    latest-tool-call exemption on the first pass; m1 IS the latest."""
    return [
        _seed(2_000),
        _opener("m0", 400_000),
        _tool("m0", 500),
        _opener("m1", 400_000),
    ]


@override_settings(LLM_INPUT_CAP_CHARS=0)
def test_stub_persisted_with_id_and_full_fields():
    """The hook must return {'messages': [clone]} for the stubbed turn and the
    clone must carry the ORIGINAL id + full field set (usage_metadata,
    additional_kwargs, response_metadata, tool_calls with ids).

    [wave-96 A2/C8 extension] same rationale as the 60-turn sim below: this
    fixture's 810K window was built against the no-ceiling 1.2M deepseek
    walk; under the 400K default the ceiling cuts the stubbed clone OUT of
    the kept window entirely (KeyError on kept_by_id['m0']) — cap=0 pins
    the pre-A2 walk these wave-69 properties were proven on."""
    msgs = _history_three_ages()
    msgs[1].usage_metadata = {"input_tokens": 10, "output_tokens": 5}
    msgs[1].additional_kwargs = {"model_provider": "openrouter"}
    msgs[1].response_metadata = {"model": "deepseek/deepseek-v4.1-flash-1017"}

    out = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})
    persisted = out.get("messages")
    assert persisted, "stub pass must persist clones via the 'messages' key"
    assert len(persisted) == 1
    clone = persisted[0]
    assert clone.id == msgs[1].id, "clone must keep the original id (no duplicate)"
    assert getattr(clone, "usage_metadata", None) == {"input_tokens": 10, "output_tokens": 5}
    assert getattr(clone, "additional_kwargs", {}).get("model_provider") == "openrouter"
    assert getattr(clone, "response_metadata", {}).get("model") == DS_ID
    tcs = getattr(clone, "tool_calls", None) or []
    assert tcs and tcs[0]["id"] == "call_m0"
    assert "SYSTEM MARKER" in tcs[0]["args"]["content"]
    # the live model input uses the stubbed clone too
    kept_by_id = {m.id: m for m in _kept(out)}
    assert "SYSTEM MARKER" in kept_by_id[clone.id].tool_calls[0]["args"]["content"]


@override_settings(LLM_INPUT_CAP_CHARS=0)
def test_stub_changes_bytes_exactly_once():
    """pass1: m0 rides full (latest-turn exemption was m1's? no — m1 is the
    newest tool-call turn, so m0 is stubbed ON pass1 here; the exactly-once
    property is what matters): bytes(m0) after the stub pass are frozen for
    every later pass.

    [wave-96 A2/C8 extension] cap=0 pins the pre-A2 1.2M walk — same
    rationale as test_stub_persisted_with_id_and_full_fields above (the
    400K default would cut the fixture's big openers and break the
    exactly-once observation this test exists to make)."""
    h = _hook(model_id=DS_ID, writer_lane=True)
    msgs = _history_three_ages()

    out1 = h({"messages": list(msgs)})
    r1 = _render(next(m for m in _kept(out1) if m.id == "m0"))
    assert "SYSTEM MARKER" in r1, "m0 must be stubbed on pass 1 (m1 is the latest)"
    persisted = out1.get("messages") or []
    state2 = [
        next((c for c in persisted if c.id == m.id), m) for m in msgs
    ]
    state2.append(_opener("m2", 400_000))

    out2 = h({"messages": state2})
    r2 = _render(next(m for m in _kept(out2) if m.id == "m0"))

    persisted2 = out2.get("messages") or []
    state3 = [next((c for c in persisted2 if c.id == m.id), m) for m in state2]
    out3 = h({"messages": state3})
    r3 = _render(next(m for m in _kept(out3) if m.id == "m0"))

    assert r2 == r3, "stubbed message changed bytes AGAIN on a later pass"
    assert "SYSTEM MARKER" in r2


# ── append-only simulation (60 turns) ─────────────────────────────────────


@override_settings(LLM_INPUT_CAP_CHARS=0)
def test_append_only_60_turns_prefix_discipline():
    """60-turn writer window under the deepseek writer cap:
    - no id ever appears twice in one turn's model input;
    - each id's rendered bytes change at most ONCE across the whole run
      (the exactly-once stub);
    - drops (when the cascade finally fires) only ever remove a contiguous
      HEAD of the previous turn's kept window — never a middle hole.

    [wave-96 A2/C8] the override pins this sim to the pre-A2 walk: under
    the new 400K default ceiling the big-turn windows (441-472K measured)
    would cap FIRST and the ``<= 1_200_000`` assertions below would stay
    green but VACUOUS — no longer exercising the 1.2M cascade this test
    exists to pin. cap=0 restores the exact wave-69 walk.
    """
    h = _hook(model_id=DS_ID, writer_lane=True)
    state: list = [_seed(30_000)]
    history_kept: list[list] = []
    seen_changes: dict = {}
    prev_cut = -1

    for turn in range(60):
        big = 400_000 if turn in (10, 25, 40) else 5_000
        state.append(_opener(f"m{turn}", big))
        state.append(_tool(f"m{turn}", 800))
        out = h({"messages": list(state)})
        kept = _kept(out)
        history_kept.append(kept)

        ids = [m.id for m in kept]
        assert len(ids) == len(set(ids)), f"turn {turn}: duplicate id in model input"

        # byte-change discipline
        prev_by_id = {m.id: _render(m) for m in history_kept[-2]} if len(history_kept) > 1 else {}
        for m in kept:
            r = _render(m)
            if m.id in prev_by_id and prev_by_id[m.id] != r:
                seen_changes[m.id] = seen_changes.get(m.id, 0) + 1
        for mid, n in seen_changes.items():
            assert n <= 1, f"{mid} changed bytes {n} times (exactly-once violated)"

        # forward-only cut: first-kept position in the STATE history never regresses
        kept_ids = set(ids)
        cut = next(i for i, m in enumerate(state) if m.id in kept_ids)
        assert cut >= prev_cut, f"turn {turn}: cut moved backward {prev_cut}→{cut}"
        prev_cut = cut

    # 3 × 400K + 57 × ~5.8K + seed ≈ 1.55M — the 1.2M cap MUST have been
    # enforced at least once (the cascade actually exercised, not vacuous)
    assert min(_total(o) for o in history_kept[-10:]) <= 1_200_000
    assert _total(history_kept[-1]) <= 1_200_000


# ── kill-switch + legacy entry point ──────────────────────────────────────


def test_kill_switch_off_returns_input_verbatim():
    h = _hook(model_id=DS_ID, writer_lane=True)
    payload = {"messages": _history_three_ages()}
    with override_settings(LLM_TRUNCATION_MODE="off"):
        out = h(payload)
    assert out is payload, "off must return the SAME dict — no stubbed-list leak"
    assert set(out.keys()) == {"messages"}, (
        f"off added synthetic keys: {set(out.keys())}"
    )


def test_legacy_zero_embed_entry_point_still_works():
    msgs = [
        _seed(500),
        _opener("a", 1_000),
        _tool("a", 500),
    ]
    out = subagents._truncate_messages({"messages": list(msgs)})
    assert _total(out) <= LEGACY_MAX


# ── real graph: add_messages updates-by-ID, never duplicates ──────────────


def test_real_react_graph_no_duplicate_ids():
    """CODE-A6 permanent pin: the hook wired through the REAL
    create_react_agent graph (writer identity, deepseek cap, big args, a
    newer tool-call turn) leaves ONE state entry per message id."""
    from langchain_core.language_models.fake_chat_models import (
        FakeMessagesListChatModel,
    )
    from langchain_core.tools import tool
    from langgraph.prebuilt import create_react_agent

    class _ToolBindingFake(FakeMessagesListChatModel):
        """The stock fake raises NotImplementedError on bind_tools."""

        def bind_tools(self, tools, **kw):
            return self

    @tool
    def echo(text: str) -> str:
        """echo back"""
        return "ok"

    big = "B" * 400_000
    responses = [
        AIMessage(
            content="",
            id="ai-first",
            tool_calls=[
                {
                    "name": "echo",
                    "args": {"text": big},
                    "id": "call-first",
                    "type": "tool_call",
                }
            ],
        ),
        AIMessage(
            content="",
            id="ai-second",
            tool_calls=[
                {"name": "echo", "args": {"text": "small"}, "id": "call-second",
                 "type": "tool_call"},
            ],
        ),
        AIMessage(content="done", id="ai-final"),
    ]

    hook = _hook(model_id=DS_ID, writer_lane=True)
    agent = create_react_agent(
        _ToolBindingFake(responses=responses),
        tools=[echo],
        prompt="test",
        pre_model_hook=hook,
    )
    out = agent.invoke(
        {"messages": [HumanMessage("go", id="human-0")]}, {"recursion_limit": 25}
    )
    ids = [m.id for m in out["messages"]]
    assert len(ids) == len(set(ids)), (
        f"duplicated state entries: {[i for i in ids if ids.count(i) > 1]}"
    )
    # append-only state: exactly seed + 3 AI + 2 tool results
    assert len(ids) == 6


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
