"""[wave-93.2 D2] Fix-cycle draft persistence — the next cycle's writer
input is the previous cycle's EDITED draft, byte-stable.

Prod shape (yeti job 2698, writer's own words at session-log seq 795):
"The workspace draft is the raw scaffold (placeholders unsubstituted) — the
previous cycle's edits were lost." Root cause (recon, verified): the
deterministic analyzer legitimately re-picks a DIFFERENT template between
cycles (the yeti site-history flip class, e.g. http_navigation → playwright),
``_should_scaffold`` keyed ALL draft protection on the
``last_writer_template == template_file`` provenance stamp, so the flipped
pick made the node overwrite the edited draft with the raw template before
the writer ran — and ``is_salvage_seed`` disarms on the same mismatch.

Contract pinned here:
- a parseable, substantial draft is refused the scaffold NO MATTER which
  template the analyzer re-picked (the flip arm);
- ``_writer_edit_base`` (the extracted EOW decision) then hands that edited
  draft to the writer context byte-stable, stamped as a flipped continuation;
- an UNPARSEABLE draft still scaffolds (garbage is never a base — the w67
  pin survives), and a THIN parseable draft still scaffolds on a flip;
- the node wires the helper in and stamps ``eow_flipped_continuation`` so
  the writer hears EDIT-MODE, not "read the template" (source pins).

Run: PYTHONPATH=/app:/app/webapp python -m pytest tests/test_wave932_d2_fix_cycle_draft.py -q
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

GRAPH_PATH = os.path.join(ROOT, "webapp", "agents", "graph.py")
SUBAGENTS_PATH = os.path.join(ROOT, "webapp", "agents", "subagents.py")

CYCLE1_MARKER = "# [cycle-1 edit] yeti extraction selectors, tester-iterated"


def _edited_draft(path, lines: int = 260) -> str:
    """A parseable, substantial draft with a cycle-1 authored marker."""
    body = [CYCLE1_MARKER, "", "def extract_extra():", '    """cycle-1 authored helper."""']
    for i in range(lines):
        body.append(f"    x{i} = {i}")
    body.append("    return [" + ", ".join(f"x{i}" for i in range(10)) + "]")
    code = "\n".join(body) + "\n"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(code)
    return code


def _unparseable_draft(path, lines: int = 300) -> str:
    code = "\n".join(
        f"def broken_{i}(:  # syntax error, line {i}" for i in range(lines)
    )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(code)
    return code


@pytest.fixture()
def workspace(tmp_path):
    """(draft_path, override_ctx): _writer_edit_base derives the draft path
    from settings.PROJECT_ROOT — point it at tmp (test_full_rerun pattern)."""
    from django.test.utils import override_settings

    ws = tmp_path / "workspace" / "yeti-com"
    ws.mkdir(parents=True)
    ctx = override_settings(PROJECT_ROOT=str(tmp_path))
    return str(ws / "scraper_draft.py"), ctx


@pytest.fixture()
def project_root(workspace):
    return workspace[1]


@pytest.fixture()
def draft_path(workspace):
    return workspace[0]


CYCLE1_STATE = {
    "last_writer_template": "http_navigation_scraper.py",
    "test_retry_count": 1,
}
# cycle-2: the analyzer's between-cycles re-pick (yeti site-history flip)
CYCLE2_STATE = dict(CYCLE1_STATE)
FLIPPED_TEMPLATE = "playwright_scraper.py"


class TestFlipNeverRevertsTheDraft:
    def test_scaffold_refused_over_edited_draft_on_template_flip(self, draft_path):
        """THE D2 test: cycle-1's edited draft on disk + cycle-2's flipped
        template pick → the scaffold must be refused. Before the fix this
        returned True and the node clobbered the draft with the raw
        template (placeholders unsubstituted)."""
        from agents import graph as g

        _edited_draft(draft_path)
        assert g._should_scaffold(CYCLE2_STATE, FLIPPED_TEMPLATE, draft_path) is False

    def test_writer_edit_base_carries_cycle1_draft_byte_stable(
        self, draft_path, project_root
    ):
        """Cycle-2 writer context: the embed base is cycle-1's edited draft,
        byte-stable, stamped as a flipped continuation."""
        from agents import graph as g

        written = _edited_draft(draft_path)
        with project_root:
            code, flipped = g._writer_edit_base(
                CYCLE2_STATE, "yeti-com", FLIPPED_TEMPLATE
            )
        assert flipped is True
        assert code == written, "the fix input must be byte-stable"
        assert CYCLE1_MARKER in code

    def test_two_cycle_simulation_no_scaffold_revert(
        self, draft_path, project_root
    ):
        """The mandate's 2-cycle sim: write cycle-1 draft, run the cycle-2
        decisions (scaffold + embed base) — the workspace draft bytes are
        unchanged and the writer input is the edited draft."""
        from agents import graph as g

        written = _edited_draft(draft_path)
        scaffold_fired = g._should_scaffold(CYCLE2_STATE, FLIPPED_TEMPLATE, draft_path)
        assert scaffold_fired is False
        with project_root:
            base, flipped = g._writer_edit_base(CYCLE2_STATE, "yeti-com", FLIPPED_TEMPLATE)
        assert flipped and base == written
        with open(draft_path, encoding="utf-8") as fh:
            assert fh.read() == written, "the workspace draft must not be touched"


class TestExistingArmsUnchanged:
    def test_unparseable_substantial_draft_still_scaffolds_on_flip(self, draft_path):
        """Garbage is never a base: unparseable + template mismatch still
        scaffolds (the w67 review pin — must survive the D2 arm)."""
        from agents import graph as g

        _unparseable_draft(draft_path)
        assert g._should_scaffold(CYCLE2_STATE, FLIPPED_TEMPLATE, draft_path) is True

    def test_thin_parseable_draft_scaffolds_on_flip(self, draft_path):
        """A parseable but THIN draft (< SALVAGE_SEED_MIN_LINES) is not the
        work we want to keep — a flip may scaffold it."""
        from agents import graph as g

        _edited_draft(draft_path, lines=20)
        assert g._should_scaffold(CYCLE2_STATE, FLIPPED_TEMPLATE, draft_path) is True

    def test_same_template_arms_unchanged(self, draft_path, project_root):
        """Pins: same-template parseable = EOW base (no scaffold, draft as
        embed base, NOT stamped flipped); lane-3 still arms on parseable."""
        from agents import graph as g

        _edited_draft(draft_path, lines=40)  # parseable, below substance bar
        assert g._should_scaffold(CYCLE1_STATE, "http_navigation_scraper.py", draft_path) is False
        with project_root:
            code, flipped = g._writer_edit_base(
                CYCLE1_STATE, "yeti-com", "http_navigation_scraper.py"
            )
        assert flipped is False
        assert CYCLE1_MARKER in code

        lane3_state = {"triage_lane": "3_patch"}
        assert g._should_scaffold(lane3_state, FLIPPED_TEMPLATE, draft_path) is False
        with project_root:
            code3, flipped3 = g._writer_edit_base(lane3_state, "yeti-com", FLIPPED_TEMPLATE)
        assert flipped3 is False
        assert code3

    def test_absent_draft_still_scaffolds(self, draft_path, project_root):
        from agents import graph as g

        assert g._should_scaffold(CYCLE2_STATE, FLIPPED_TEMPLATE, draft_path) is True
        with project_root:
            code, flipped = g._writer_edit_base(CYCLE2_STATE, "yeti-com", FLIPPED_TEMPLATE)
        assert code == "" and flipped is False


class TestNodeWiring:
    def test_eow_block_uses_the_helper(self):
        """Source pins: the node's EOW block is wired through
        _writer_edit_base and the scaffold write stays gated on
        _should_scaffold."""
        src = open(GRAPH_PATH, encoding="utf-8").read()
        assert "_writer_edit_base(state, slug, _template_file)" in src
        assert 'if _should_scaffold(state, _sc_tpl, _sc_draft):' in src
        assert '"eow_flipped_continuation": _eow_flipped' in src

    def test_writer_brief_has_flipped_continuation_edit_mode(self):
        """The writer must hear EDIT-MODE for a flipped continuation —
        otherwise it restarts from the raw template and discards the
        previous cycle's edits (the exact prod shape)."""
        src = open(SUBAGENTS_PATH, encoding="utf-8").read()
        assert "eow_flipped_continuation" in src
        assert "CONTINUE THE EXISTING DRAFT (template pick rotated)" in src
        assert "embedded above BYTE-STABLE" in src
