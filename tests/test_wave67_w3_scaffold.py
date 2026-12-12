"""[wave-67 W3] Scaffold assembly-at-node.

RCA 1370 (zwilling, healthy job): the template was IN the writer's system
prompt and still got re-typed by hand — ~40% of a 33.6k-char monolithic
completion was transport/CLI boilerplate, and the hand-rolled transport then
triggered an 18.9-min contract-violation remand (6 lint-REJECTED edits). Plan
line: "Transport/ladder/CLI sections copied verbatim from the selected
template AT NODE LEVEL (not gate-rejection); tier selection via template +
env constants — never writer edits... Writer authors only extraction."

Design:
- ``agents.scaffold.build_scaffold`` fills the template's site placeholders
  deterministically from state ({SITE_NAME}/{SITE_URL}/{PLATFORM}/{SITE_SLUG}/
  {OUTPUT_KEY}/{STEALTH} — cloak via the SAME ``_needs_cloak`` rule
  run_execution stages, never a writer guess), then inserts the
  ``[WAVE67-SCAFFOLD]`` authorship markers around the extraction region where
  reliable anchors exist (http_navigation today; others = constants-only
  fallback — assembly never blocks on prose drift).
- ``_invoke_code_writer`` writes the scaffold to
  ``workspace/{slug}/scraper_draft.py`` on WRITE MODE only (EOW fix cycles
  keep the writer's draft) and flags ``scaffold_active`` into the brief.
- The brief's tail directive swaps: scaffold mode = ``edit_file`` the
  pre-assembled draft, never rewrite transport; write mode = today's prose
  byte-identical.

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_w3_scaffold.py -q'
"""
from __future__ import annotations

import ast
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

graph = pytest.importorskip("agents.graph")
scaffold = pytest.importorskip("agents.scaffold")
subagents = pytest.importorskip("agents.subagents")

SLUG = "w3-scaffold-example-com"

_TMPL_DIR = os.path.join(ROOT, "templates")


def _state(**over):
    st = {
        "job_id": 0,
        "site_slug": SLUG,
        "site_name": "W3 Scaffold Example",
        "url": "https://w3-scaffold-example.com/shop",
        "platform": "shopify",
        "content_type_config": {"output_key": "products"},
        "messages": [],
    }
    st.update(over)
    return st


def _read(p):
    with open(p, encoding="utf-8") as fh:
        return fh.read()


class TestBuildScaffold:
    def test_site_constants_filled_from_state(self):
        out = scaffold.build_scaffold(
            _read(os.path.join(_TMPL_DIR, "requests_scraper.py")),
            "requests_scraper.py",
            _state(),
        )
        assert 'SITE_NAME = "W3 Scaffold Example"' in out
        assert 'SITE_URL = "https://w3-scaffold-example.com"' in out
        assert 'PLATFORM = "shopify"' in out
        assert f'SITE_SLUG = "{SLUG}"' in out
        assert "{SITE_NAME}" not in out and "{SITE_SLUG}" not in out

    def test_output_key_filled_from_content_type_config(self):
        tmpl = 'OUTPUT_KEY = "{OUTPUT_KEY}"\n'
        out = scaffold.build_scaffold(tmpl, "no-such-template.py", _state())
        assert 'OUTPUT_KEY = "products"' in out

    def test_output_key_defaults_to_products_without_config(self):
        tmpl = 'OUTPUT_KEY = "{OUTPUT_KEY}"\n'
        out = scaffold.build_scaffold(
            tmpl, "no-such-template.py", _state(content_type_config={})
        )
        assert 'OUTPUT_KEY = "products"' in out

    def test_stealth_cloak_for_antibot_site(self, monkeypatch):
        tmpl = 'STEALTH = "{STEALTH}"\n'
        out = scaffold.build_scaffold(
            tmpl,
            "no-such-template.py",
            _state(probe_result={"anti_bot": {"detected": True}}),
        )
        assert 'STEALTH = "cloak"' in out

    def test_stealth_none_for_plain_site(self):
        tmpl = 'STEALTH = "{STEALTH}"\n'
        out = scaffold.build_scaffold(tmpl, "no-such-template.py", _state())
        assert 'STEALTH = "none"' in out

    def test_markers_around_http_navigation_extraction_region(self):
        """http_navigation has clean banner anchors — the authorship markers
        wrap its Phase-2 extraction region, transport stays above BEGIN."""
        out = scaffold.build_scaffold(
            _read(os.path.join(_TMPL_DIR, "http_navigation_scraper.py")),
            "http_navigation_scraper.py",
            _state(),
        )
        assert scaffold.is_scaffolded(out), "markers present"
        i_begin = out.index(scaffold.SCAFFOLD_BEGIN)
        i_end = out.index(scaffold.SCAFFOLD_END)
        assert i_begin < i_end
        # transport/ladder contract is ABOVE the authorship region
        assert "_FETCH_TEXT" in out[:i_begin]
        assert "_get_fetch_text" in out[:i_begin]
        assert "Phase 2: Extraction" in out[:i_begin]
        # the Phase-2 extraction constants sit INSIDE the authorship region
        assert "SCRAPING_METHOD" in out[i_begin:i_end]
        assert "PROXY_TIER" in out[i_begin:i_end]
        assert "DELAY_BETWEEN_REQUESTS" in out[i_begin:i_end]
        # the Output section (OUTPUT_KEY) lives BELOW the END marker
        assert "OUTPUT_KEY" in out[i_end:]
        # the CLI/env-gate contract (file bottom, main()) survives intact
        assert 'os.environ.get("SCRAPER_LISTING_URL"' in out
        assert "argparse" in out

    def test_unknown_template_gets_constants_only_fallback(self):
        """No anchor entry (or drifted banners) → constants-filled scaffold,
        no markers, no exception — assembly never blocks."""
        tmpl = 'SITE_NAME = "{SITE_NAME}"\nVALUE = 1\n'
        out = scaffold.build_scaffold(tmpl, "totally_unknown.py", _state())
        assert 'SITE_NAME = "W3 Scaffold Example"' in out
        assert not scaffold.is_scaffolded(out)

    def test_scaffold_parses_for_every_selectable_template(self):
        """Every template the selector can return must scaffold into valid
        Python (placeholders only ever lived inside string literals)."""
        from agents.template_selector import select_template_file

        strategies = [
            {"scraper_analysis": {"strategy": s}}
            for s in (
                "http_requests", "http_navigation", "playwright",
                "internal_api", "",
            )
        ] + [
            {"navigation_analysis": {"data_source": "ssr_div_list"}},
            {"navigation_analysis": {"api_endpoint": {"url": "https://x.com/a"}}},
        ]
        seen = set()
        for st in strategies:
            full = _state(**st)
            name = select_template_file(full)
            seen.add(name)
            out = scaffold.build_scaffold(
                _read(os.path.join(_TMPL_DIR, name)), name, full
            )
            ast.parse(out)  # must never emit an unparseable draft
            # bare placeholders (``DELAY = {DELAY}`` set-literals) parse but
            # are F821-DEAD — every writer edit would be gate-rejected
            assert not re.search(r"=\s*\{[A-Z][A-Z_]*\}", out), (
                f"bare placeholder left in {name} — F821-dead scaffold"
            )
        assert "http_navigation_scraper.py" in seen

    def test_real_anchor_banners_exist_in_pinned_template(self):
        """Anchor drift guard: if the template's banners move/rename, this
        pins the table to be updated WITH the template (not silently)."""
        src = _read(os.path.join(_TMPL_DIR, "http_navigation_scraper.py"))
        start, end = scaffold._SCAFFOLD_ANCHORS["http_navigation_scraper.py"]
        assert start in src and end in src


class TestNodeWritesScaffold:
    @pytest.fixture()
    def quiet_writer(self, monkeypatch, tmp_path):
        import shutil

        # the node resolves templates under PROJECT_ROOT — ship the real one
        tpl_dir = tmp_path / "templates"
        tpl_dir.mkdir()
        shutil.copy(
            os.path.join(_TMPL_DIR, "requests_scraper.py"),
            tpl_dir / "requests_scraper.py",
        )
        monkeypatch.setattr(graph, "_notify_phase", lambda *a, **k: None)
        monkeypatch.setattr(graph, "_log_event_row", lambda *a, **k: None)
        monkeypatch.setattr(graph, "_log_agent_context", lambda *a, **k: None)
        monkeypatch.setattr(graph, "_persist_agent_logs", lambda *a, **k: None)
        monkeypatch.setattr(graph, "_start_heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(graph, "_stop_heartbeat", lambda *a, **k: None)
        monkeypatch.setattr(graph, "_writer_window_gate", lambda job_id: None)
        monkeypatch.setattr(
            graph, "_writer_post_death_timeout",
            lambda state, cfg: 600, raising=False,
        )
        monkeypatch.setattr(
            graph, "_invoke_agent_with_timeout",
            lambda agent, messages, cfg, name, job_id, **kw: agent.invoke(messages),
        )
        monkeypatch.setattr(
            graph, "_log_writer_embed_row", lambda *a, **k: None,
            raising=False,
        )
        monkeypatch.setattr(
            graph, "_select_template_file", lambda state: "requests_scraper.py"
        )
        monkeypatch.setattr(
            graph, "_get_project_root", lambda: str(tmp_path)
        )
        seen = {}

        class _Stub:
            def invoke(self, messages):
                seen["draft_at_invoke"] = os.path.isfile(
                    os.path.join(
                        str(tmp_path), "workspace", SLUG, "scraper_draft.py"
                    )
                )
                return {"messages": ["done"]}

        monkeypatch.setattr(
            graph, "create_code_writer", lambda site_slug="", **kw: _Stub()
        )
        monkeypatch.setattr(
            graph, "build_code_writer_message",
            lambda state: seen.setdefault("msg_state", dict(state)) or ["msg"],
        )
        return tmp_path, seen

    def test_scaffold_written_before_the_agent_runs(self, quiet_writer):
        """Write mode: the draft EXISTS (scaffold) by the time the agent is
        invoked, carries the markers, and the brief is told scaffold_active."""
        tmp_path, seen = quiet_writer
        graph._invoke_code_writer(_state(), {})
        draft = os.path.join(
            str(tmp_path), "workspace", SLUG, "scraper_draft.py"
        )
        assert seen["draft_at_invoke"] is True, (
            "the scaffold precedes the agent invoke"
        )
        # requests template has no anchor entry → constants-only scaffold
        # (markers are http_navigation-only by design); the constants fill
        # is the scaffold proof here
        assert 'SITE_NAME = "W3 Scaffold Example"' in _read(draft)
        assert seen["msg_state"].get("scaffold_active") is True

    def test_eow_cycle_never_overwrites_the_draft(self, quiet_writer):
        """Same-template fix cycle: the writer's draft is the base — the node
        must NOT clobber it with a fresh scaffold."""
        tmp_path, seen = quiet_writer
        ws = tmp_path / "workspace" / SLUG
        ws.mkdir(parents=True)
        draft = ws / "scraper_draft.py"
        draft.write_text("X = 'writer-owns-me'\n")
        graph._invoke_code_writer(
            _state(last_writer_template="requests_scraper.py"), {}
        )
        assert "writer-owns-me" in _read(str(draft)), (
            "EOW keeps the writer's draft"
        )
        assert seen["msg_state"].get("scaffold_active") is False

    def test_template_read_failure_degrades_to_legacy(self, quiet_writer, monkeypatch):
        """Unreadable template → no scaffold, legacy write-mode brief."""
        tmp_path, seen = quiet_writer
        monkeypatch.setattr(
            graph, "_select_template_file", lambda state: "missing_template.py"
        )
        graph._invoke_code_writer(_state(), {})
        assert seen["msg_state"].get("scaffold_active") is False


class TestBriefScaffoldMode:
    def test_scaffold_brief_swaps_the_write_directive(self):
        msg = subagents.build_code_writer_message(_state(scaffold_active=True))
        text = msg[0].content
        assert "PRE-ASSEMBLED" in text
        assert "edit_file" in text
        assert "[WAVE67-SCAFFOLD]" in text
        assert "src.http_fetch" in text, "ladder is wired — never hand-roll"
        assert "You MUST call write_file to save the scraper" not in text

    def test_scaffold_brief_keeps_the_cli_contract(self):
        msg = subagents.build_code_writer_message(_state(scaffold_active=True))
        text = msg[0].content
        assert "HARD CONTRACT" in text
        assert "SCRAPER_LISTING_URL" in text

    def test_write_mode_prose_unchanged(self):
        """Without the flag, today's byte-identical write directive (pinned
        by test_cli_contract_prompt et al. — no behavior drift)."""
        msg = subagents.build_code_writer_message(_state())
        text = msg[0].content
        assert "You MUST call write_file to save the scraper" in text
        assert "PRE-ASSEMBLED" not in text


class TestW3SourcePins:
    def test_node_scaffold_write_precedes_message_build(self):
        src = _read(os.path.join(ROOT, "webapp", "agents", "graph.py"))
        i_scaffold = src.index("from .scaffold import build_scaffold")
        # [wave-70] the merge grew "writer_repair_policy" (tail branch input);
        # the pin's intent is ORDER: scaffold assembly still precedes the brief.
        i_msg = src.index(
            'messages = build_code_writer_message(\n'
            '            {\n'
            '                **state,\n'
            '                "scaffold_active": _scaffold_active,\n'
            '                "writer_repair_policy": _w24_repair_policy,\n'
            '                # [wave-93.2 D2] the EDIT-MODE hint must match the embed:\n'
            '                # when the base is a flipped continuation the writer must\n'
            '                # hear "continue the edited draft", not "read the template".\n'
            '                "eow_flipped_continuation": _eow_flipped,\n'
            '            }\n'
            '        )'
        )
        assert i_scaffold < i_msg, (
            "scaffold assembly lands before the brief is built"
        )
