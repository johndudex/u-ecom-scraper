"""[wave-68-bonus] The playground dead-choice net.

RCA (docs/plans/wave68-bonus-bugfixes-rca-plan.md, Part B): the dropdown
offered ``browser_traverse`` (never wired anywhere — dead on arrival at
a66e33f, and the DEFAULT selected option) and ``scraper_analyzer`` (a true
regression — dispatchable Jun 26→Jul 22, then a66e33f made the node
deterministic, dropped it from AGENT_PROMPT_MAP, and kept the choice), so
both choices KeyError'd every run with a bare ``'name'`` in the error box.
5,430 green tests missed it because nothing pinned the cross-map invariant
and no test ever fired a playground run.

Rule adopted here: the OFFERED surface must resolve in the DISPATCH surface,
and the guards must fail friendly. One invariant line would have caught the
regression the day it landed.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.conf import settings  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from django.test import Client  # noqa: E402
from django.urls import reverse  # noqa: E402

pytest.importorskip("scraper.models")

from scraper.models import AgentPlayground  # noqa: E402

User = get_user_model()

# [test_views.py idiom] DebugAutoLogin makes auth nondeterministic — out.
NO_AUTO_LOGIN = [m for m in settings.MIDDLEWARE if "DebugAutoLogin" not in m]

DEAD_NAMES = ["browser_traverse", "scraper_analyzer"]


def _agent_map():
    from agents.subagents import AGENT_PROMPT_MAP

    return AGENT_PROMPT_MAP


class TestCrossMapInvariant:
    def test_every_playable_choice_resolves_in_the_dispatch_map(self):
        """THE net: dispatch is a bare AGENT_PROMPT_MAP[agent_name] index, so
        any choice outside the map KeyErrors the run. Would have caught
        a66e33f the day it landed."""
        playable = {name for name, _ in AgentPlayground.AGENT_CHOICES}
        assert playable <= set(_agent_map()), (
            f"choices not dispatchable: {sorted(playable - set(_agent_map()))}"
        )

    def test_playable_agents_computed_guard_agrees(self):
        assert AgentPlayground.playable_agents() == [
            name for name, _ in AgentPlayground.AGENT_CHOICES
        ]

    def test_the_two_shipped_dead_names_are_gone(self):
        offered = {name for name, _ in AgentPlayground.AGENT_CHOICES}
        for dead in DEAD_NAMES:
            assert dead not in offered


@pytest.mark.django_db
class TestViewGuard:
    @pytest.fixture
    def client(self, settings):
        settings.MIDDLEWARE = NO_AUTO_LOGIN
        c = Client()
        admin = User.objects.create_superuser("pg-admin", password="pw")
        c.force_login(admin)
        return c

    def _post(self, client, agent_name, prompt="Run."):
        return client.post(
            reverse("agent_playground"),
            {"agent_name": agent_name, "prompt": prompt},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def test_dead_choice_is_rejected_friendly(self, client):
        for dead in DEAD_NAMES:
            resp = self._post(client, dead)
            assert resp.status_code == 400, dead
            body = resp.json()["error"]
            assert "not a playground-playable agent" in body, dead
            assert "site_analyzer" in body  # names the playable set
        assert AgentPlayground.objects.count() == 0  # nothing rowed

    def test_live_choice_creates_and_dispatches(self, client):
        with patch("scraper.tasks.run_agent_task") as task:
            task.delay.return_value.id = "tid-1"
            resp = self._post(client, "site_analyzer")
        assert resp.status_code == 200
        assert resp.json()["status"] == AgentPlayground.STATUS_PENDING
        assert AgentPlayground.objects.count() == 1
        task.delay.assert_called_once()

    def test_empty_input_still_400s_first(self, client):
        assert self._post(client, "").status_code == 400


@pytest.mark.django_db
class TestTaskGuard:
    """Defense in depth: rows can still carry a dead name via API paths or
    from before the prune (create() bypasses choices validation) — the task
    must fail FRIENDLY, not KeyError."""

    def test_legacy_dead_row_fails_with_playable_list(self):
        pg = AgentPlayground.objects.create(
            agent_name="scraper_analyzer", prompt="Run."
        )
        from scraper.tasks import run_agent_task

        run_agent_task.apply(args=(pg.id,))
        pg.refresh_from_db()
        assert pg.status == AgentPlayground.STATUS_FAILED
        assert "not a playground-playable agent" in (pg.error_message or "")
        assert "site_analyzer" in (pg.error_message or "")
        assert "KeyError" not in (pg.error_message or "")
        assert pg.completed_at is not None


@pytest.mark.django_db
class TestPageTruth:
    def _get(self, settings):
        settings.MIDDLEWARE = NO_AUTO_LOGIN
        c = Client()
        admin = User.objects.create_superuser("pg-admin2", password="pw")
        c.force_login(admin)
        return c.get(reverse("agent_playground"))

    def test_dropdown_defaults_to_site_analyzer_without_dead_options(self, settings):
        resp = self._get(settings)
        assert resp.status_code == 200
        body = resp.content.decode()
        # default is a live agent
        assert '<option value="site_analyzer" selected>' in body
        # neither dead name appears anywhere (options, default prompts JSON)
        for dead in DEAD_NAMES:
            assert dead not in body

    def test_default_prompts_carry_no_ghosts(self):
        from scraper.views import _DEFAULT_PROMPTS

        assert "browser_traverse" not in _DEFAULT_PROMPTS
        assert "scraper_analyzer" not in _DEFAULT_PROMPTS


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
