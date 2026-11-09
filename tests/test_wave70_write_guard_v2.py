"""[wave-70 D2] Write guard v2: patch policy blocks rewrites, legacy = v1.

v1 (wave-24) bounces ONE bare draft write then admits the second; any
non-empty full_rewrite_reason whitelists. Under PATCH policy that softness
is the bug (prod 1645: the writer followed the nudge, re-issued with a
reason, got a sanctioned 6.2M-token regeneration). v2 semantics:

- PATCH: bare draft write_file is REJECTED (nudged) on every attempt until
  2 rejections have accumulated per cycle — then the deterministic fallback
  authorizes rewrites for the rest of the cycle (explicit, counted, logged
  escape instead of the default). full_rewrite_reason is NOT honored.
- LEGACY (default): v1 semantics byte-for-byte — the wave-24 pin suite must
  pass unmodified. Kill switch forces legacy at derivation time (policy gate
  tests); here we pin that the guard dispatches purely on the policy signal.
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import agents.subagents as sub  # noqa: E402


class _FakeTool:
    def __init__(self, name, result="ok"):
        self.name = name
        self._result = result
        self.calls = []

        def _func(*args, **kwargs):
            self.calls.append((args, kwargs))
            return self._result

        self.func = _func


DRAFT = "workspace/wthn-com/scraper_draft.py"


class TestPatchPolicyGuard:
    def _wrapped(self, policy="patch", codefix=True):
        t_policy = sub._writer_repair_policy.set(policy)
        t_fix = sub._writer_codefix_cycle.set(codefix)
        tools = [_FakeTool("write_file"), _FakeTool("edit_file")]
        try:
            return sub._apply_codefix_write_guard(tools)
        finally:
            sub._writer_repair_policy.reset(t_policy)
            sub._writer_codefix_cycle.reset(t_fix)

    def test_first_bare_write_rejected(self):
        w = self._wrapped()
        out = w[0].func(path=DRAFT, content="# regen")
        assert "edit_file" in out and w[0].calls == []

    def test_second_bare_write_also_rejected(self):
        w = self._wrapped()
        w[0].func(path=DRAFT, content="# regen 1")
        w[0].func(path=DRAFT, content="# regen 2")
        assert w[0].calls == [], "2nd bare write must NOT hit disk under patch"

    def test_fallback_authorizes_after_two_rejections(self):
        """The deterministic escape: 2 rejections per cycle, then rewrites
        are admitted — patch mode must never be why a window ends with zero
        writes. Worst case = today + 1 extra call, never unbounded."""
        w = self._wrapped()
        w[0].func(path=DRAFT, content="# regen 1")  # bounce 1
        w[0].func(path=DRAFT, content="# regen 2")  # bounce 2
        out = w[0].func(path=DRAFT, content="# regen 3")  # authorized
        assert out == "ok"
        assert len(w[0].calls) == 1

    def test_full_rewrite_reason_not_honored_under_patch(self):
        """The reason escape is a LEGACY concept — under patch it must not
        whitelist (that escape is how 1645's sanctioned rewrites happened)."""
        w = self._wrapped()
        out = w[0].func(
            path=DRAFT, content="# regen", full_rewrite_reason="template drift"
        )
        assert w[0].calls == [] and "edit_file" in out

    def test_reason_kwargs_popped_on_admitted_writes(self):
        """After the fallback admits rewrites, a reason-carrying write must
        not double-pass the kwarg into the wrapped chain (critique M4)."""
        w = self._wrapped()
        w[0].func(path=DRAFT, content="# r1")
        w[0].func(path=DRAFT, content="# r2")
        w[0].func(path=DRAFT, content="# r3", full_rewrite_reason="why")
        args, kwargs = w[0].calls[-1]
        assert "full_rewrite_reason" not in kwargs

    def test_fallback_counter_spans_invocation_windows(self):
        """The latch is per agent instance (one cycle = main + syntax + CLI
        windows share it), so 2 rejections in the main window authorize the
        syntax/CLI windows too — no per-window reset."""
        w = self._wrapped()
        w[0].func(path=DRAFT, content="# r1")
        w[0].func(path=DRAFT, content="# r2")
        # later window chatter then another draft write:
        w[0].func(path="workspace/wthn-com/probe.py", content="x")
        assert w[0].func(path=DRAFT, content="# r3") == "ok"

    def test_non_draft_paths_and_edit_file_untouched(self):
        w = self._wrapped()
        assert w[0].func(path="workspace/wthn-com/input_urls.json", content="[]") == "ok"
        assert w[1].func(path=DRAFT, old_string="a", new_string="b") == "ok"


class TestLegacyPolicyIsV1:
    def test_v1_nudge_once_then_admit(self):
        t = sub._writer_repair_policy.set("legacy")
        tc = sub._writer_codefix_cycle.set(True)
        tools = [_FakeTool("write_file")]
        try:
            w = sub._apply_codefix_write_guard(tools)
        finally:
            sub._writer_repair_policy.reset(t)
            sub._writer_codefix_cycle.reset(tc)
        first = w[0].func(path=DRAFT, content="# regen")
        second = w[0].func(path=DRAFT, content="# regen 2")
        assert "full_rewrite_reason" in first  # v1 nudge advertises the escape
        assert second == "ok"  # v1 admits the second bare write

    def test_default_policy_is_legacy(self):
        """No wave-70 signal → exactly the wave-24 behavior. This is the
        regression guard: the hottest path (first drafts) arms nothing."""
        tc = sub._writer_codefix_cycle.set(True)
        tools = [_FakeTool("write_file")]
        try:
            w = sub._apply_codefix_write_guard(tools)
        finally:
            sub._writer_codefix_cycle.reset(tc)
        first = w[0].func(path=DRAFT, content="# regen")
        second = w[0].func(path=DRAFT, content="# regen 2")
        assert "full_rewrite_reason" in first and second == "ok"

    def test_disarmed_when_not_a_codefix_cycle(self):
        t = sub._writer_repair_policy.set("patch")
        tools = [_FakeTool("write_file")]
        try:
            w = sub._apply_codefix_write_guard(tools)
        finally:
            sub._writer_repair_policy.reset(t)
        out = w[0].func(path=DRAFT, content="# regen")
        assert out == "ok" and len(w[0].calls) == 1, (
            "patch policy can only arm where _w24_codefix arms — a patch "
            "signal without a codefix cycle must NOT intercept"
        )
