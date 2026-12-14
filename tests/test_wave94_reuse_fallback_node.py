"""[wave-94] Same-site listing-reuse lane — the fallback NODE (plan_impl_reuse
§3 tests 8-node-half + 11; §1.8 listing_reuse_fallback.py).

After the one-shot fallback the job must be byte-shape-identical to today's
fresh path: every skip flag False, the stale verdict gone, the stale draft
purged (so _writer_edit_base cannot arm its continuation leg), the D10
counters reset, and the stamp flipped fell_back (inert for every == "baseline"
gate).

Run: docker compose exec -T django bash -c 'cd /app/webapp && python -m pytest /app/tests/test_wave94_reuse_fallback_node.py -q'
"""
from __future__ import annotations

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

pytestmark = [pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fm_is_project_root(tmp_path, monkeypatch):
    """[R31 fixture] The wave-94 evidence/decision accessors read the archive
    via src.artifacts (the File Master) — the channel setup_workspace's
    _restore_from_archive hydrates exclusively. In tests FM storage IS the
    tmp PROJECT_ROOT tree: file-planting helpers keep working and no test
    ever touches the real File Master. Only `exists`/`read`/`write` are
    stubbed — read_text/read_json/write_text/write_json resolve the module
    globals at call time, so they route through these; tests that capture FM
    writes (fm_captures) override `write` after this fixture cleanly."""
    import src.artifacts as artifacts

    base = tmp_path

    def _p(key):
        return base / str(key)

    monkeypatch.setattr(artifacts, "exists", lambda key: _p(key).is_file())
    monkeypatch.setattr(
        artifacts, "read", lambda key, timeout=None: _p(key).read_bytes()
    )
    monkeypatch.setattr(
        artifacts, "write", lambda key, data: _p(key).write_bytes(data) or 0
    )


URL_NEW = "https://reuse-fb.example/collections/new-listing"
URL_OLD = "https://reuse-fb.example/collections/old-listing"
SLUG = "reuse-fb-example"


def _stamp(**extra):
    base = {
        "stage": "baseline",
        "source_job_id": 17,
        "prior_listing": URL_OLD,
        "new_listing": URL_NEW,
        "evidence": {
            "evidence_tier_graph": "archive_report_pass",
            "source_discovered": 100,
            "source_discovered_rung": "prior.product_count",
        },
        "baseline_attempts": 0,
    }
    base.update(extra)
    return base


def _state(**extra):
    base = {
        "job_id": 0,
        "url": URL_NEW,
        "site_slug": SLUG,
        "input_mode": "list_page",
        "search_criteria": URL_NEW,
        "target_fields": ["title", "price"],
        "page_type": "product",
        "skip_site_analysis": True,
        "skip_product_analysis": True,
        "skip_code_generation": True,
        "known_site_rerun": True,
        "nav_changed": False,
        "test_report": {"overall_assessment": "FAIL", "confidence_score": 0.0},
        "test_retry_count": 1,
        "tester_wall_clock_timeouts": 1,
        "draft_absent_count": 1,
        "test_retest_count": 1,
        "forced_retest_count": 1,
        "mutated_verdict_retests": 1,
        "ladder_repairs": 1,
        "reuse_listing": _stamp(),
    }
    base.update(extra)
    return base


def _plant_baseline_workspace(tmp_path):
    """The reuse-baseline shape: the FM-restored production draft + baseline
    cycle artifacts + the preserved decision artifact + the 5 analysis files
    naming the wipe's blind-spot classes."""
    ws = tmp_path / "workspace" / SLUG
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "scraper_draft.py").write_text("# production scraper restored as draft\n")
    (ws / "output_123.json").write_text('{"rows": []}')
    (ws / "probe_output_x.json").write_text('{"probe": 1}')
    (ws / "input_urls.json").write_text(json.dumps({"urls": [URL_OLD]}))
    (ws / "site_analysis.json").write_text("{}")
    (ws / "product_analysis.json").write_text("{}")
    (ws / "navigation_analysis.json").write_text("{}")
    (ws / "scraper_analysis.json").write_text("{}")
    (ws / "test_report.json").write_text('{"overall_assessment": "FAIL"}')
    (ws / "reuse_decision.json").write_text(
        json.dumps({"stage": "baseline", "outcome": "baseline_started"})
    )
    return ws


def _node():
    from agents.nodes.listing_reuse_fallback import listing_reuse_fallback

    return listing_reuse_fallback


class TestFallbackNodeMechanics:
    """Test 8 (node half) + R19 #3 wipe shape + R3-1 T11 guard."""

    def test_command_goto_and_flags(self, tmp_path):
        from django.test.utils import override_settings

        _plant_baseline_workspace(tmp_path)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = _node()(_state())
        assert cmd.goto == "check_accessibility"
        upd = cmd.update
        assert upd["skip_site_analysis"] is False
        assert upd["skip_product_analysis"] is False
        assert upd["skip_code_generation"] is False
        assert upd["nav_changed"] is True
        assert upd["known_site_rerun"] is False
        assert upd["test_report"] is None

    def test_wipe_shape_all_but_decision_artifact(self, tmp_path):
        """[R19 #3 / B3] The purge is the WIPE shape — every planted file is
        gone except reuse_decision.json (the restored scraper_draft.py
        included; no fixed-list blind spots)."""
        from django.test.utils import override_settings

        ws = _plant_baseline_workspace(tmp_path)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            _node()(_state())
        surviving = sorted(p.name for p in ws.iterdir())
        assert surviving == ["reuse_decision.json"], (
            "the wipe must remove EVERY baseline-cycle artifact including the "
            "restored scraper_draft.py and input_urls.json — a surviving "
            "draft would arm _writer_edit_base's continuation leg"
        )

    def test_stamp_flipped_fell_back_counter_incremented(self, tmp_path):
        from django.test.utils import override_settings

        _plant_baseline_workspace(tmp_path)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = _node()(_state())
        stamp = cmd.update["reuse_listing"]
        assert stamp["stage"] == "fell_back"
        assert stamp["baseline_attempts"] == 1
        assert stamp["source_job_id"] == 17, "provenance survives the flip"

    def test_d10_counters_reset_repairs_kept(self, tmp_path):
        """[D10] The six tester-side counters reset; ladder_repairs (and the
        undeclared gate_repairs) stay — a repeat trip on a fresh writer draft
        is an honest signal."""
        from django.test.utils import override_settings

        _plant_baseline_workspace(tmp_path)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = _node()(_state())
        upd = cmd.update
        assert upd["test_retry_count"] == 0
        assert upd["tester_wall_clock_timeouts"] == 0
        assert upd["draft_absent_count"] == 0
        assert upd["test_retest_count"] == 0
        assert upd["forced_retest_count"] == 0
        assert upd["mutated_verdict_retests"] == 0
        assert "ladder_repairs" not in upd, "KEEP: repairs survive the fallback"

    def test_sibling_registered_tombstones_not_deletes(self, tmp_path):
        """[R3-1] T11 guard: with a live sibling invocation registered for the
        slug the purge TOMBSTONES (preserve-never-destroy rename into
        workspace/_trash/) and the Command still fires — the state deltas are
        the load-bearing half."""
        from django.test.utils import override_settings

        from agents import invocation_registry

        ws = _plant_baseline_workspace(tmp_path)
        token = invocation_registry.register(SLUG, 999)
        try:
            with override_settings(PROJECT_ROOT=str(tmp_path)):
                cmd = _node()(_state())
            assert cmd.goto == "check_accessibility"
            stamp = cmd.update["reuse_listing"]
            assert stamp["stage"] == "fell_back"
            if ws.exists():
                # Either the tree was left intact (nothing deleted) or the
                # tombstone moved it and only the honesty write's fresh
                # decision artifact sits at the old path.
                names = sorted(p.name for p in ws.iterdir())
                if "scraper_draft.py" in names:
                    assert "input_urls.json" in names, (
                        "nothing was deleted — the sibling keeps a coherent tree"
                    )
                else:
                    assert names == ["reuse_decision.json"]
            else:
                # tombstoned wholesale — nothing destroyed, preserved in trash
                trash = tmp_path / "workspace" / "_trash"
                assert trash.exists()
                preserved = [p.name for p in trash.rglob("scraper_draft.py")]
                assert preserved, "the tombstone preserves the sibling tree"
        finally:
            invocation_registry.unregister(SLUG, 999, token)

    def test_purge_failure_still_fires_command(self, tmp_path, monkeypatch):
        """All writes best-effort: a purge failure logs and continues."""
        import importlib

        from django.test.utils import override_settings

        def boom(ws, preserve=None):
            raise RuntimeError("volume gone")

        sw_mod = importlib.import_module("agents.nodes.setup_workspace")
        monkeypatch.setattr(sw_mod, "_clean_stale_artifacts", boom)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            cmd = _node()(_state())
        assert cmd.goto == "check_accessibility"
        assert cmd.update["reuse_listing"]["stage"] == "fell_back"

    def test_artifact_updated_to_fell_back(self, tmp_path):
        from django.test.utils import override_settings

        ws = _plant_baseline_workspace(tmp_path)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            _node()(_state())
        decision = json.loads((ws / "reuse_decision.json").read_text())
        assert decision["stage"] == "fell_back"
        assert decision["outcome"] == "fell_back_full_build"
        assert decision["evidence"].get("fallback_detector")


class TestPostFallbackIdentity:
    """Test 11: the re-entered pipeline must be today's fresh path."""

    def test_writer_edit_base_cannot_arm_after_fallback(self, tmp_path):
        """[B3] With the draft purged, the re-entered writer's
        _writer_edit_base continuation leg is False and _should_scaffold
        scaffolds — no stale-production-draft edit."""
        from django.test.utils import override_settings

        from agents.graph import _should_scaffold, _writer_edit_base

        ws = _plant_baseline_workspace(tmp_path)
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            _node()(_state())
        assert not (ws / "scraper_draft.py").exists()
        st = _state()
        st.pop("test_report")
        template_file = "navigation_scraper.py"
        draft_path = str(ws / "scraper_draft.py")
        with override_settings(PROJECT_ROOT=str(tmp_path)):
            code, flipped = _writer_edit_base(st, SLUG, template_file)
            scaffold = _should_scaffold(st, template_file, draft_path)
        assert code == "" and flipped is False, (
            "the continuation leg must be False — the stale production draft "
            "was purged, the writer writes fresh"
        )
        assert scaffold is True

    def test_stage_fell_back_makes_guard_inert(self):
        """[D9/M2] A FAIL report on a fell_back state takes TODAY's cascade
        destination — the reuse guard compares stage == 'baseline' exactly."""
        from agents.nodes.route_after_testing import route_after_testing

        st = _state(
            test_report={
                "overall_assessment": "FAIL",
                "confidence_score": 0.4,
                "issues": [{"severity": "medium", "message": "x"}],
                "phases_tested": {"phase1_discovery": True},
                "discovery_coverage": {
                    "ran_phase1": True,
                    "discovered_urls": 5,
                    "stop_reason": "complete",
                },
            },
            reuse_listing=_stamp(stage="fell_back", baseline_attempts=1),
        )
        dest = route_after_testing(st)
        assert dest != "reuse_fallback"

    def test_fell_back_chains_include_promotion_again(self):
        """The chain gates compare stage == 'baseline' exactly — a fell_back
        run re-walks the normal order."""
        from agents.nodes.run_execution import listing_primary_chain

        st = _state(
            navigation_analysis={"discovery": {"listing_url": URL_OLD}},
            reuse_listing=_stamp(stage="fell_back", baseline_attempts=1),
        )
        chain = listing_primary_chain(st)
        assert (URL_OLD, "promotion") in chain

    def test_fell_back_seed_write_resumes(self, tmp_path):
        """The seed skip compares 'baseline' exactly — a fell_back re-entry
        keeps the wave-14 seed contract."""
        from agents.nodes.setup_workspace import _seed_urls_for_workspace

        st = _state(
            input_urls=[URL_NEW],
            reuse_listing=_stamp(stage="fell_back", baseline_attempts=1),
        )
        assert _seed_urls_for_workspace(st, [URL_NEW]) == [URL_NEW]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
