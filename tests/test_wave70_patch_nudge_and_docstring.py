"""[wave-70 B1] Patch nudge text + tool docstring must not teach the escape.

The v1 nudge (`_REWRITE_NUDGE_TEXT`) promises "re-issue with a non-empty
full_rewrite_reason … your NEXT write_file will go through" — under PATCH
policy both promises are false, so reusing it would manufacture exactly the
thrash wave-70 kills. The write_file docstring has the same problem: its
schema advertises the reason escape on every call (critique B1: "the schema
itself will teach the writer to escape").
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


class TestPatchNudgeText:
    def test_patch_nudge_exists_and_is_distinct(self):
        assert hasattr(sub, "_PATCH_NUDGE_TEXT")
        assert sub._PATCH_NUDGE_TEXT != sub._REWRITE_NUDGE_TEXT

    def test_no_reason_escape_promised(self):
        assert "full_rewrite_reason" not in sub._PATCH_NUDGE_TEXT, (
            "the reason escape is NOT honored under patch — advertising it "
            "in the nudge manufactures a guaranteed second rejection"
        )

    def test_no_next_write_will_go_through_promise(self):
        assert "will go through" not in sub._PATCH_NUDGE_TEXT, (
            "under patch the next write does NOT go through (2-bounce "
            "fallback first) — the promise is false"
        )

    def test_points_at_edit_file_and_harness_authorization(self):
        txt = sub._PATCH_NUDGE_TEXT.lower()
        assert "edit_file" in txt
        assert "harness" in txt or "authoriz" in txt, (
            "the patch tail/nudge must not claim an absolute block — a "
            "mid-window fallback authorization must not contradict the "
            "written contract (critique B4)"
        )


class TestWriteFileDocstringPolicyAware:
    def _docstring_block(self):
        path = os.path.join(
            ROOT, "webapp", "agents", "tools", "filesystem_tools.py"
        )
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        return src[src.index("def write_file("):src.index("def edit_file(")]

    def test_docstring_notes_patch_cycles_reject(self):
        block = self._docstring_block().lower()
        assert "patch" in block, (
            "the tool schema must tell the writer that on patch-repair "
            "cycles the guard rejects draft rewrites regardless of the "
            "reason — otherwise every call advertises the escape"
        )

    def test_reason_docstring_scoped_to_legacy_cycles(self):
        block = self._docstring_block().lower()
        assert "legacy" in block or "only" in block, (
            "the reason param must be documented as honored only on "
            "legacy/rewrite-authorized cycles"
        )
