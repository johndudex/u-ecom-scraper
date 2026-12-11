"""[wave-96 A2] Pre-model input ceiling — ``LLM_INPUT_CAP_CHARS`` (+ writer hatch).

Spec: docs/plans/wave96-stability-package-plan.md REV 2 §3.3 / §4 (A2 test
list) / §8.2 (the Q1-honest disposition).

RED-first discipline: every test marked RED below failed before the
implementation existed — the knobs were absent from settings.py and
``_make_pre_model_hook`` had no ceiling, so every "the cap binds" assertion
ran against an uncapped walk. Tests marked GREEN-pin pass before AND after:
they pin behavior that must survive the ceiling (mode='off' precedence;
the cap-0 byte-identity reference — pre-A2 the hook ignored the knob
entirely, so THAT comparison is vacuously true before and must stay true
after; the RED driver in that test is the differs-from-default assertion).

What the ceiling is (§8.2, stated plainly): an ANTI-REGROWTH guardrail
against the 1.2M legal max, default 400000 = 1.3× the worst RCA-observed
window (~310K) → binds on nothing observed. It is NOT the OOM fix and would
not have prevented the ratchet incident (A1/A1b/B1 are that cure). The
ceiling only changes the budget number the existing walk targets — seed
never trimmed, cascade hard-cap, forward-only floor, arg stubs untouched.

Kill switches: ``LLM_INPUT_CAP_CHARS=0`` (wave-69 byte-identical),
``LLM_TRUNCATION_MODE='off'`` (whole hook no-op — wins FIRST, before any
ceiling is read).
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.conf import settings  # noqa: E402
from django.test import override_settings  # noqa: E402
from langchain_core.messages import (  # noqa: E402
    AIMessage,
    HumanMessage,
    ToolMessage,
)

subagents = importlib.import_module("agents.subagents")  # noqa: E402

DS_ID = "deepseek-chat"  # plan §4 A2: the hook's budget path verbatim
DEFAULT_CAP = 400_000


# ── helpers (the wave-69 construction pattern) ───────────────────────────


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


def _seed(chars: int = 200) -> HumanMessage:
    return HumanMessage(content="s" * chars, id="seed")


def _opener(mid: str, arg_chars: int = 1_500, content: str = "") -> AIMessage:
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


def _tool(mid: str, chars: int = 300) -> ToolMessage:
    return ToolMessage(
        content="r" * chars, tool_call_id=f"call_{mid}", id=f"tool_{mid}"
    )


def _budget_input(pairs: int, arg_chars: int, tool_chars: int, seed_chars: int = 200):
    """seed + `pairs` (opener, tool) pairs — ids opener_i/tool_i, oldest first."""
    msgs = [_seed(seed_chars)]
    for i in range(pairs):
        msgs.append(_opener(f"m{i}", arg_chars))
        msgs.append(_tool(f"m{i}", tool_chars))
    return msgs


def _hook(model_id: str = DS_ID, writer_lane: bool = True, embed: int = 0):
    return subagents._make_pre_model_hook(
        embed, model_id=model_id, writer_lane=writer_lane
    )


def _content_input(n_msgs: int, msg_chars: int = 7_000, seed_chars: int = 30_000):
    """seed + `n_msgs` plain content-heavy AIMessages (ids a0..a{n-1}).

    Big windows MUST be built from message CONTENT, not tool-call args:
    the wave-58 stub elides every arg value over 400 chars before the
    budget walk, so arg-bulk windows collapse to stub-marker sizes and a
    ">400K" fixture would ride at ~80K (seen live in the RED run). Default
    7000-char messages stay under the step-1 per-msg cap (8000) so NO
    rebuild happens — ids survive, which the untouched-window assertions
    rely on: 60 × 7K + 30K seed = 450K, inside (400K, 1.2M]."""
    msgs = [_seed(seed_chars)]
    for i in range(n_msgs):
        msgs.append(AIMessage(content="C" * msg_chars, id=f"a{i}"))
    return msgs


# ── settings + lazy readers ──────────────────────────────────────────────


def test_settings_defaults():
    """[RED] The knobs exist with the Q1-disposition defaults: global
    400000 (binds on nothing observed), writer hatch closed (0 = follow
    the global cap)."""
    assert settings.LLM_INPUT_CAP_CHARS == 400_000
    assert settings.LLM_INPUT_CAP_CHARS_WRITER == 0


def test_lazy_readers_tolerant():
    """[RED] The readers exist next to ``_trunc_max_chars_deepseek`` and
    return their defaults when the settings object lacks the attributes
    (same tolerant style — an ImportError/AttributeError path must never
    break the hook)."""
    bare = SimpleNamespace()  # a settings object with NO truncation attrs
    with patch("django.conf.settings", bare):
        assert subagents._trunc_input_cap_chars() == DEFAULT_CAP
        assert subagents._trunc_input_cap_chars_writer() == 0


# ── the ceiling binds, AFTER lane resolution, inside the same walk ───────


def test_ceiling_applied_after_lane_resolution():
    """[RED] Plan §4 A2 verbatim: a message list whose newest pair-complete
    suffix exceeds an overridden 2,000-char test cap; writer-lane deepseek
    hook (lane resolution puts the budget at 1.2M FIRST) — the ceiling must
    override that resolved budget DOWN, the serialized llm_input_messages
    must fit it, and the SEED must be present untrimmed (the ceiling only
    changes the budget number the existing walk targets)."""
    msgs = _budget_input(pairs=3, arg_chars=5_000, tool_chars=1_000)  # ~19K
    with override_settings(LLM_INPUT_CAP_CHARS=2_000):
        out = _hook(model_id="deepseek-chat", writer_lane=True)(
            {"messages": list(msgs)}
        )
    total = _total(out)
    assert total <= 2_000 + 400, (
        f"ceiling ignored: walked window shipped {total} chars against a "
        "2,000-char ceiling (applied after lane resolution — 1.2M budget "
        "must lose to the ceiling)"
    )
    kept = _kept(out)
    seed = next(m for m in kept if getattr(m, "id", None) == "seed")
    assert seed.content == "s" * 200, "seed must never be trimmed"
    # pair-safe: no orphan ToolMessage at the cut boundary
    kept_ids = {getattr(m, "id", None) for m in kept}
    for m in kept:
        tcid = getattr(m, "tool_call_id", None)
        if tcid:
            assert tcid[len("call_") :] in kept_ids, f"orphan {getattr(m, 'id', None)}"


def test_ceiling_binds_at_default_400k():
    """[RED] The brief's bind case at the SHIPPED default: a hook instance
    whose resolved budget is the 1.2M deepseek writer cap, given a ~510K
    content-bulk window, must cut to ≤400K — at the default, with no
    overrides. (Pre-A2 the same window rode the 1.2M lane cap untouched.)"""
    msgs = _content_input(n_msgs=60, msg_chars=7_000, seed_chars=30_000)
    assert _total({"llm_input_messages": msgs}) > DEFAULT_CAP, (
        "fixture must exceed 400K"
    )
    out = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})
    total = _total(out)
    assert total <= DEFAULT_CAP + 2_000, (
        f"default 400K ceiling did not bind: shipped {total} chars"
    )
    assert total < _total({"llm_input_messages": msgs}), "window was not cut at all"


# ── kill switch: 0 = wave-69 byte-identical ──────────────────────────────


def test_kill_switch_zero_disables():
    """[RED driver + GREEN-pin reference] ``LLM_INPUT_CAP_CHARS=0`` +
    writer deepseek → the budget equals ``_trunc_max_chars_deepseek()``
    (wave-69 identical).

    - byte-identity claim [GREEN-pin — vacuously true pre-A2 since the
      pre-A2 hook ignored the knob]: output(cap=0) is BYTE-IDENTICAL to
      output(cap=1200000), the no-bind reference (a ceiling ≥ the resolved
      budget can never fire, so both ride the plain 1.2M walk).
    - the RED driver: cap-0 must DIFFER from the default-cap run on the
      same window — pre-A2 all three runs were identical because no knob
      was read; post-A2 the default caps the window and cap-0 does not.
    """
    msgs = _content_input(n_msgs=60, msg_chars=7_000, seed_chars=30_000)
    window_total = _total({"llm_input_messages": msgs})
    assert DEFAULT_CAP < window_total <= 1_200_000, (
        "fixture must sit between the ceiling and the deepseek writer cap"
    )

    with override_settings(LLM_INPUT_CAP_CHARS=0):
        assert subagents._trunc_input_cap_chars() == 0
        out_off = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})
    with override_settings(LLM_INPUT_CAP_CHARS=1_200_000):
        out_big = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})
    out_def = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})

    # byte-identity: cap-0 == no-bind reference (the wave-69 walk verbatim)
    assert [_render(m) for m in _kept(out_off)] == [
        _render(m) for m in _kept(out_big)
    ], "cap=0 must be byte-identical to the wave-69 no-ceiling walk"
    ids = [getattr(m, "id", None) for m in _kept(out_off)]
    assert ids == [m.id for m in msgs], "cap=0 dropped or reordered history"

    # RED driver: the default cap must actually bind where cap-0 does not
    assert [_render(m) for m in _kept(out_def)] != [
        _render(m) for m in _kept(out_off)
    ], (
        "default 400K ceiling had no effect over cap=0 — the knob is not "
        "read (pre-A2 failure mode)"
    )


# ── writer escape hatch ──────────────────────────────────────────────────


def test_writer_override_replaces_global_for_writer_lane():
    """[RED] Plan §4 A2 verbatim: WRITER=99999 → writer budget = 99999
    REGARDLESS of the global (set to 60000 here — the writer override wins
    the ``or``). Window ~129K content-bulk: exceeds BOTH caps, so the
    writer must be cut to its 99999 override, not the deeper 60000 global.

    NOTE on the non-writer lane: [w96-a2 lane-scope fix] §3.3 prose wins —
    WRITER>0 caps the WRITER LANE ONLY; other lanes keep the global. (The
    plan's original ``writer or global`` snippet coincided with the prose
    in every realistic config — the escalation trigger sets 1.2M, which
    cannot bind a 180K non-writer budget — but a LOW WRITER value would
    have silently capped non-writer lanes below their own budgets.)"""
    msgs = _content_input(n_msgs=16, msg_chars=20_000, seed_chars=200)
    with override_settings(
        LLM_INPUT_CAP_CHARS=60_000, LLM_INPUT_CAP_CHARS_WRITER=99_999
    ):
        w_out = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})
        nw_out = _hook(model_id=DS_ID, writer_lane=False)({"messages": list(msgs)})
    w_total = _total(w_out)
    assert 60_000 < w_total <= 99_999 + 2_000, (
        f"writer override did not replace the global: shipped {w_total} "
        "(must ride 99999, not the 60000 global)"
    )
    # [w96-a2 lane-scope fix] §3.3 PROSE semantics: WRITER>0 overrides the
    # WRITER LANE only; every other lane keeps the GLOBAL. The non-writer
    # rides its own 60K global, NOT the writer's 99999 (the pre-fix
    # verbatim snippet applied the writer value to every lane).
    nw_total = _total(nw_out)
    assert nw_total <= 60_000 + 2_000, (
        f"writer hatch leaked into the non-writer lane: shipped {nw_total} "
        "(must ride the 60000 global, not the 99999 writer override)"
    )
    # and with the hatch closed, the non-writer rides the global down
    with override_settings(LLM_INPUT_CAP_CHARS=60_000):
        nw_closed = _hook(model_id=DS_ID, writer_lane=False)({"messages": list(msgs)})
    assert _total(nw_closed) <= 60_000 + 2_000, (
        f"closed hatch must leave the global binding on non-writer lanes: "
        f"shipped {_total(nw_closed)}"
    )


def test_writer_hatch_is_lane_scoped():
    """[RED][w96-a2 lane-scope fix] §3.3 prose: WRITER>0 overrides the
    WRITER LANE ONLY. A non-writer hook instance with WRITER=99999 and
    global=60000 must ride the 60000 GLOBAL — the pre-fix verbatim
    snippet (``writer or global``) applied the writer value to EVERY
    lane, so a low WRITER value would silently cap non-writer lanes
    below their own budgets (naming lie + footgun)."""
    msgs = _content_input(n_msgs=16, msg_chars=20_000, seed_chars=200)
    with override_settings(
        LLM_INPUT_CAP_CHARS=60_000, LLM_INPUT_CAP_CHARS_WRITER=99_999
    ):
        nw_out = _hook(model_id=DS_ID, writer_lane=False)({"messages": list(msgs)})
    nw_total = _total(nw_out)
    assert nw_total <= 60_000 + 2_000, (
        f"writer hatch leaked into the non-writer lane: shipped {nw_total} "
        "(must ride the 60000 global, not the 99999 writer override)"
    )


def test_writer_hatch_exempts_writer_only():
    """[RED] The §3.3 escalation hatch: WRITER=1200000 exempts the writer
    lane entirely (a ~510K content-bulk window rides the 1.2M cap
    untouched) while the closed hatch (WRITER=0, default) leaves the same
    lane under the 400K global ceiling."""
    msgs = _content_input(n_msgs=60, msg_chars=7_000, seed_chars=30_000)
    with override_settings(LLM_INPUT_CAP_CHARS_WRITER=1_200_000):
        w_out = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})
    assert _total(w_out) > DEFAULT_CAP, "writer hatch failed to exempt the lane"
    ids = [getattr(m, "id", None) for m in _kept(w_out)]
    assert ids == [m.id for m in msgs], "exempted writer still lost history"

    out_def = _hook(model_id=DS_ID, writer_lane=True)({"messages": list(msgs)})
    assert _total(out_def) <= DEFAULT_CAP + 2_000, (
        f"closed hatch must leave the global ceiling binding: shipped {_total(out_def)}"
    )


# ── forward-only floor under the ceiling ─────────────────────────────────


def _first_kept_index(state: list, kept: list) -> int:
    kept_ids = {getattr(m, "id", None) for m in kept}
    return next(i for i, m in enumerate(state) if m.id in kept_ids)


def test_forward_only_floor_respected_under_ceiling():
    """[RED] Plan §4 A2 verbatim: two successive calls on the SAME hook
    instance (the floor is per-instance, subagents.py ``_cut_state``) with
    a shrinking cap never re-cut shallower than the first cut — and a
    third call with the cap grown BACK must not re-widen either (the
    forward-only floor holds under the ceiling in both directions)."""
    h = _hook(model_id=DS_ID, writer_lane=True)

    state1 = _budget_input(pairs=6, arg_chars=1_500, tool_chars=300)
    with override_settings(LLM_INPUT_CAP_CHARS=4_000):
        out1 = h({"messages": list(state1)})
    cut1 = _first_kept_index(state1, _kept(out1))
    assert _total(out1) <= 4_000 + 400, (
        f"first call did not cut to the ceiling: {_total(out1)} chars — "
        "pre-A2 failure mode (no knob read, 1.2M walk, window untouched)"
    )

    state2 = state1 + [_opener("m6", 1_500), _tool("m6", 300)]
    with override_settings(LLM_INPUT_CAP_CHARS=3_000):
        out2 = h({"messages": list(state2)})
    cut2 = _first_kept_index(state2, _kept(out2))
    assert _total(out2) <= 3_000 + 400, f"second ceiling ignored: {_total(out2)} chars"
    assert cut2 >= cut1, (
        f"shrinking cap re-cut SHALLOWER: floor {cut1} → {cut2} "
        "(forward-only floor violated under the ceiling)"
    )

    state3 = state2 + [_opener("m7", 1_500), _tool("m7", 300)]
    with override_settings(LLM_INPUT_CAP_CHARS=4_000):
        out3 = h({"messages": list(state3)})
    cut3 = _first_kept_index(state3, _kept(out3))
    assert cut3 >= cut1, (
        f"cap grown back re-widened the window: floor {cut1} → {cut3} "
        "(the cut never moves backward, ceiling or not)"
    )


# ── mode='off' precedence ────────────────────────────────────────────────


def test_mode_off_wins_before_ceiling():
    """[GREEN-pin] ``LLM_TRUNCATION_MODE='off'`` returns the input verbatim
    BEFORE any ceiling is read — with an absurd 200-char cap set, the hook
    must still be a no-op (the same dict object, no synthetic keys). Passed
    before AND after A2: the mode check has always been the first line of
    the hook; the ceiling must be applied strictly after it."""
    h = _hook(model_id=DS_ID, writer_lane=True)
    payload = {"messages": _budget_input(pairs=3, arg_chars=5_000, tool_chars=1_000)}
    with override_settings(LLM_TRUNCATION_MODE="off", LLM_INPUT_CAP_CHARS=200):
        out = h(payload)
    assert out is payload, "off must return the SAME dict — ceiling must not fire"
    assert set(out.keys()) == {"messages"}, (
        f"off added synthetic keys: {set(out.keys())}"
    )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
