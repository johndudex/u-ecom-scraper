"""[wave-68 e2e RCA fix] known_site_rerun — un-shadow the [QW-2] gate.

Live catch (jobs 681-683): _accessibility_goto sets skip_site_analysis=True
for EVERY navigation/list_page/search_term job (latency optimization —
site_analyzer unused on the browser path), and navigate_skill_review's
[QW-2] guard read that SAME flag as the known-site-re-run marker. The
router's optimization shadowed the marker: nav_skill_review self-skipped on
EVERY fresh nav job — "first-run learning is the point of this node" was
dead for the whole navigation input mode.

The split: check_tracker's rescrape branch (the only place the known-site
semantics exist) writes ``known_site_rerun``; nav_skill_review guards on
THAT. Router-set skip_site_analysis no longer gates the node.
"""

import os
import sys
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "webapp")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from agents.nodes.navigate_skill_review import navigate_skill_review  # noqa: E402
from langgraph.types import Command  # noqa: E402
from scraper.models import Site  # noqa: E402


def _nav_state(**extra):
    state = {"job_id": 999001, "site_slug": "gate-test-com", "input_mode": "list_page"}
    state.update(extra)
    return state


@pytest.fixture
def findings_file(tmp_path, monkeypatch):
    """The node reads PROJECT_ROOT/workspace/{slug}/navigation_findings.json."""
    ws = tmp_path / "workspace" / "gate-test-com"
    ws.mkdir(parents=True)
    (ws / "navigation_findings.json").write_text("{}")
    from django.conf import settings

    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    return ws / "navigation_findings.json"


@pytest.fixture
def quiet_node(monkeypatch):
    """Silence the graph helpers + late imports the node pulls in past the
    gate so the test exercises ONLY the gate decision."""
    monkeypatch.setattr(
        "agents.nodes.navigate_skill_review._invoke_agent_with_timeout",
        mock.MagicMock(return_value={"messages": []}),
    )
    for name in (
        "_start_heartbeat",
        "_stop_heartbeat",
        "_log_agent_context",
        "_persist_agent_logs",
    ):
        monkeypatch.setattr(
            f"agents.nodes.navigate_skill_review.{name}", mock.MagicMock()
        )
    monkeypatch.setattr(
        "agents.nodes.navigate_skill_review._agent_config",
        mock.MagicMock(return_value={}),
    )
    monkeypatch.setattr(
        "agents.subagents.build_nav_skill_review_message",
        mock.MagicMock(return_value=[]),
    )


@pytest.mark.django_db
class TestGateSplit:
    def test_fresh_nav_job_router_flag_does_not_gate(
        self, findings_file, caplog, quiet_node
    ):
        """THE regression pin: the router's skip_site_analysis=True on a FRESH
        nav job must NOT trigger the known-site skip — the agent runs."""
        with mock.patch("agents.subagents.create_nav_skill_review") as factory:
            factory.return_value = mock.MagicMock()
            with caplog.at_level("INFO"):
                out = navigate_skill_review(
                    _nav_state(skip_site_analysis=True)  # router-set, fresh site
                )
        assert factory.called, (
            "a fresh nav job must run first-run skill review even though the "
            "router set skip_site_analysis (jobs 681-683 RCA)"
        )
        assert not any("known-site re-run" in r.message for r in caplog.records)
        assert isinstance(out, dict)

    def test_known_site_rerun_still_gates(self, findings_file, caplog, quiet_node):
        """The true known-site marker keeps the skip (tail latency saved)."""
        with mock.patch("agents.subagents.create_nav_skill_review") as factory:
            with caplog.at_level("INFO"):
                out = navigate_skill_review(
                    _nav_state(skip_site_analysis=True, known_site_rerun=True)
                )
        assert not factory.called
        assert any("known-site re-run" in r.message for r in caplog.records)
        assert out == {}

    def test_missing_findings_still_skips(
        self, tmp_path, monkeypatch, caplog, quiet_node
    ):
        from django.conf import settings

        monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
        with mock.patch("agents.subagents.create_nav_skill_review") as factory:
            out = navigate_skill_review(_nav_state())
        assert not factory.called
        assert out == {}


@pytest.mark.django_db
class TestCheckTrackerWritesMarker:
    def test_rescrape_branch_writes_known_site_rerun(self, db, monkeypatch):
        """The writer side: a known-site rescrape Command carries
        known_site_rerun=True (nav_skill_review's only gate signal)."""
        from agents.nodes.check_tracker import check_tracker
        from django.utils import timezone
        from scraper.models import ScrapeJob

        # The resume-log writes a SessionLog row for a job that doesn't exist
        # here; the swallow poisons the test transaction (teardown error).
        # Patch at the source — agents.nodes' __init__ rebinds `check_tracker`
        # to the function, so the module path is unreachable for setattr.
        monkeypatch.setattr("agents.graph._log_event_row", mock.MagicMock())

        Site.objects.create(
            url="https://gatetest.example.com",
            slug="gatetest-com",
            name="GateTest",
            status="complete",
        )
        # skip_site=True needs a prior COMPLETED job for this URL (the
        # selective-rescrape diff judges against it).
        ScrapeJob.objects.create(
            url="https://gatetest.example.com",
            status=ScrapeJob.STATUS_COMPLETED,
            input_mode="list_page",
            completed_at=timezone.now(),
        )
        state = {
            "job_id": 999002,
            "url": "https://gatetest.example.com",
            "site_slug": "gatetest-com",
            "input_mode": "list_page",
            "rescrape": True,  # routes to the selective-rescrape branch (no interrupt)
        }
        out = check_tracker(state)
        assert isinstance(out, Command), out
        update = getattr(out, "update", out)
        assert update.get("known_site_rerun") is True, (
            "check_tracker must stamp the known-site marker — it is the only "
            "writer of the TRUE known-site semantics"
        )
        assert update.get("skip_site_analysis") is True

    def test_new_site_does_not_write_the_marker(self, db):
        from agents.nodes.check_tracker import check_tracker

        state = {
            "job_id": 999003,
            "url": "https://brandfresh.example.com/",
            "site_slug": "brandfresh-com",
            "input_mode": "url_list",
        }
        out = check_tracker(state)
        assert isinstance(out, Command), out
        update = getattr(out, "update", out)
        assert update.get("known_site_rerun") is not True


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
