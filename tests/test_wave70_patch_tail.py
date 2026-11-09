"""[wave-70 D3] Kill the contradictory tail on patch cycles.

`scaffold_active` is False on every codefix cycle (proof chain:
`_should_scaffold` returns False exactly when template matches + draft
parses — the same condition that arms `_w24_codefix`). So every repair
window renders "CRITICAL: You MUST call write_file" while Retry/Fix Mode
says targeted edit — the writer is ORDERED to regenerate (root cause
candidate #1 of the 1645 thrash). On patch cycles the tail must swap to an
edit-only contract; legacy cycles keep today's prose byte-identically.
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

BUILDER_PATH = os.path.join(ROOT, "webapp", "agents", "subagents.py")


def _builder_src():
    with open(BUILDER_PATH, encoding="utf-8") as fh:
        return fh.read()


def _builder_body():
    src = _builder_src()
    start = src.index("def build_code_writer_message(")
    # next top-level def after the builder
    end = src.index("\ndef ", start + 10)
    return src[start:end]


class TestPatchTailBranch:
    def test_patch_branch_exists_and_gated_on_state_field(self):
        body = _builder_body()
        assert 'state.get("writer_repair_policy")' in body, (
            "the tail must branch on the declared state field (the builder "
            "runs BEFORE the ContextVar stamps — it cannot read them)"
        )

    def test_patch_tail_is_edit_only_with_harness_escape(self):
        body = _builder_body()
        # extract ONLY the patch branch: from the policy gate to the legacy
        # anchor string (the slice must not swallow the legacy branch)
        i = body.index("writer_repair_policy")
        j = body.index("You MUST call write_file", i)
        patch_block = body[i:j]
        assert "edit_file" in patch_block
        assert "harness" in patch_block or "authoriz" in patch_block, (
            "not an absolute block — the mid-window fallback authorization "
            "must not contradict the tail (critique B4)"
        )
        assert "MUST call write_file" not in patch_block, (
            "the patch tail must not order the regeneration"
        )

    def test_legacy_tail_prose_byte_identical(self):
        body = _builder_body()
        assert (
            "**CRITICAL: You MUST call write_file to save the scraper to "
            in body
        ), "legacy prose is pinned by test_cli_contract_prompt et al."

    def test_scaffold_branch_untouched(self):
        body = _builder_body()
        assert "SCAFFOLD MODE" in body
        assert body.index("SCAFFOLD MODE") < body.index("MUST call write_file")


class TestTailMonotonicity:
    def test_only_one_must_call_write_file_string(self):
        """Exactly one legacy ordering string — the patch branch must not
        leak a second copy that a later refactor could mis-gate."""
        body = _builder_body()
        assert body.count("MUST call write_file") == 1
