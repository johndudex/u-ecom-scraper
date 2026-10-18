"""[wave-68 D4] AgentModelConfigAdmin — CRUD, honest Test action, warnings.

The admin is the single operator's control surface for per-agent models.
Design contracts pinned here:

- The "effective now" column shows the LIVE resolution (env models visible,
  zero drift) from the web process's point of view.
- save_model stamps ``updated_by`` and writes a TRUE old→new into the change
  message (form.instance arrives pre-mutated — the automatic diff would
  compare new against new).
- Warnings never block: enabled+blank model, litellm row with routing off
  (web-process view), field-map/utility-small latency contract, litellm arm
  with empty LITELLM_FALLBACK_MODEL (the silent incumbent completion).
- The Test action catches the real failure modes BEFORE a job burns: proxy
  400 on tools=, reasoning-drown (max_tokens floor 1024 — measured: GLM's
  reasoning consumed a 64-token budget entirely), streaming instability. A
  routing RuntimeError renders as the NAMED diagnosis.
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
from django.conf import settings  # noqa: E402
from django.contrib import admin as dj_admin  # noqa: E402
from django.contrib import messages as dj_messages  # noqa: E402
from django.contrib.admin import AdminSite  # noqa: E402
from django.contrib.auth.models import User  # noqa: E402
from django.contrib.messages.storage.fallback import FallbackStorage  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from scraper.admin import AgentModelConfigAdmin  # noqa: E402
from scraper.models import AgentModelConfig  # noqa: E402


@pytest.fixture
def admin():
    return AgentModelConfigAdmin(AgentModelConfig, AdminSite())


@pytest.fixture
def superuser(db):
    return User.objects.create_superuser("w68admin", "w68@example.com", "x")


@pytest.fixture
def rf():
    return RequestFactory()


def _req(rf, superuser):
    req = rf.post("/admin/scraper/agentmodelconfig/")
    req.user = superuser
    # RequestFactory requests carry no message storage — message_user would
    # raise MessageFailure. Attach the standard fallback storage.
    req.session = "session"
    req._messages = FallbackStorage(req)
    return req


class TestAdminSurface:
    def test_registered_with_list_contract(self):
        ma = dj_admin.site._registry.get(AgentModelConfig)
        assert ma is not None, "admin must be registered"
        assert "model" in ma.list_editable and "enabled" in ma.list_editable
        assert ma.list_display_links == ("agent",), (
            "list_editable members must not be links (Django breaks otherwise)"
        )
        assert list(ma.ordering) == ["agent"]
        assert set(ma.readonly_fields) >= {"updated_at", "updated_by"}

    @pytest.mark.django_db
    def test_effective_now_shows_admin_row(self, admin, db):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="glm-5.3-flash", enabled=True
        )
        row = AgentModelConfig.objects.get(agent="cleanup")
        assert admin.effective_now(row) == "glm-5.3-flash (admin)"

    @pytest.mark.django_db
    def test_effective_now_shows_env_fallthrough(self, admin, db):
        AgentModelConfig.objects.filter(agent="utility-small").update(
            model="", enabled=False
        )
        row = AgentModelConfig.objects.get(agent="utility-small")
        with mock.patch.object(settings, "ZAI_SMALL_MODEL", "env-small-model"):
            assert admin.effective_now(row) == "env-small-model (env)"

    def test_model_widget_binds_datalist(self, admin):
        form_cls = admin.get_form(request=None)
        widget = form_cls.base_fields["model"].widget
        assert widget.attrs.get("list") == "model_catalog", (
            "the model input must reference the catalog datalist"
        )


class TestGetLLMMaxTokens:
    """[wave-68 e2e Step 2 catch] get_llm must accept max_tokens — the Test
    action passes it (reasoning-drown floor) and the mock-based unit test
    missed that the REAL signature rejects it (TypeError at the proxy)."""

    def test_get_llm_forwards_max_tokens(self):
        from agents.llm import get_llm

        client = get_llm(model="glm-5.3-flash", max_tokens=1024)
        assert client.max_tokens == 1024

    def test_get_llm_default_has_no_max_tokens(self):
        from agents.llm import get_llm

        client = get_llm(model="glm-5.3-flash")
        assert client.max_tokens is None


@pytest.mark.django_db
class TestSaveModel:
    def test_stamps_updated_by_and_true_old_new(self, admin, superuser, rf, db):
        from django.contrib.admin.models import LogEntry
        from django.contrib.contenttypes.models import ContentType

        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="glm-5.3-flash", enabled=True
        )
        row = AgentModelConfig.objects.get(agent="cleanup")
        row.model = "litellm/openrouter/z-ai/glm-5.3-flash"  # pre-mutated form
        req = _req(rf, superuser)
        admin.save_model(req, row, form=None, change=True)
        row.refresh_from_db()
        assert row.updated_by == superuser
        msgs = list(
            LogEntry.objects.filter(
                object_id=str(row.pk),
                content_type=ContentType.objects.get_for_model(AgentModelConfig),
            )
            .order_by("-id")
            .values_list("change_message", flat=True)
        )
        assert msgs, "a LogEntry must exist for the save"
        joined = "\n".join(msgs)
        assert "glm-5.3-flash" in joined
        assert "litellm/openrouter/z-ai/glm-5.3-flash" in joined, (
            "the change message must carry the TRUE old→new, not Django's "
            "field-name-only default"
        )

    @pytest.mark.django_db
    def test_enabled_blank_model_warns(self, admin, superuser, rf, db):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="old-model", enabled=True
        )
        row = AgentModelConfig.objects.get(agent="cleanup")
        row.model = ""
        admin.message_user = mock.MagicMock()
        admin.save_model(_req(rf, superuser), row, form=None, change=True)
        warned = [
            c for c in admin.message_user.call_args_list
            if c.args[1:2] and "blank" in str(c.args[1]).lower()
        ]
        assert warned, "enabled row with blank model must warn (follows env)"

    @pytest.mark.django_db
    def test_litellm_row_routing_off_warns_web_process_view(self, admin, superuser, rf, db):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="litellm/openrouter/z-ai/glm-5.3-flash", enabled=True
        )
        row = AgentModelConfig.objects.get(agent="cleanup")
        admin.message_user = mock.MagicMock()
        with mock.patch.object(settings, "LITELLM_ENABLED", False):
            admin.save_model(_req(rf, superuser), row, form=None, change=True)
        warned = [
            c for c in admin.message_user.call_args_list
            if c.args[1:2] and "routing" in str(c.args[1]).lower()
        ]
        assert warned, "litellm row with routing unavailable must warn"

    @pytest.mark.django_db
    def test_utility_litellm_latency_contract_warns(self, admin, superuser, rf, db):
        AgentModelConfig.objects.filter(agent="field-map").update(
            model="litellm/openrouter/z-ai/glm-5.3-flash", enabled=True
        )
        row = AgentModelConfig.objects.get(agent="field-map")
        admin.message_user = mock.MagicMock()
        admin.save_model(_req(rf, superuser), row, form=None, change=True)
        warned = [
            c for c in admin.message_user.call_args_list
            if c.args[1:2] and "20s" in str(c.args[1])
        ]
        assert warned, "field-map on a proxy model must warn the latency contract"

    @pytest.mark.django_db
    def test_empty_fallback_incumbent_completion_warns(self, admin, superuser, rf, db):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="litellm/openrouter/z-ai/glm-5.3-flash", enabled=True
        )
        row = AgentModelConfig.objects.get(agent="cleanup")
        admin.message_user = mock.MagicMock()
        with mock.patch.object(settings, "LITELLM_ENABLED", True), \
                mock.patch.object(settings, "LITELLM_API_KEY", "k"), \
                mock.patch.object(settings, "LITELLM_FALLBACK_MODEL", ""):
            admin.save_model(_req(rf, superuser), row, form=None, change=True)
        warned = [
            c for c in admin.message_user.call_args_list
            if c.args[1:2] and "LITELLM_FALLBACK_MODEL" in str(c.args[1])
        ]
        assert warned, (
            "an armed litellm row with no fallback must warn that the arm "
            "silently completes on the incumbent after 4 breaker failures"
        )


@pytest.mark.django_db
class TestModelTestAction:
    def _row(self, db):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="litellm/openrouter/z-ai/glm-5.3-flash", enabled=True
        )
        return AgentModelConfig.objects.get(agent="cleanup")

    def test_action_reports_tool_call_success(self, admin, superuser, rf, db):
        from langchain_core.messages import AIMessage

        row = self._row(db)
        req = _req(rf, superuser)
        admin.message_user = mock.MagicMock()

        fake_client = mock.MagicMock()
        fake_client.invoke.return_value = AIMessage(
            content="",
            tool_calls=[{"name": "noop", "args": {}, "id": "t1"}],
        )
        with mock.patch("agents.llm.get_llm", return_value=fake_client) as gl, \
                mock.patch("agents.llm.resolve_agent_model",
                           return_value=(row.model, "admin")):
            admin.run_model_test(req, [row])
        assert gl.call_args.kwargs.get("max_tokens") == 1024, (
            "below ~512 the reasoning burn eats the whole budget (measured "
            "on glm-5.3-flash: 64 tokens → finish=length, zero tool calls)"
        )
        assert gl.call_args.kwargs.get("timeout") == 60, (
            "the classified ladder sleeps up to ~195s on transients — a hung "
            "web request otherwise blocks a gunicorn worker for minutes"
        )
        call = admin.message_user.call_args
        assert call.kwargs.get("level") == dj_messages.SUCCESS
        assert "tool call" in str(call.args[1]).lower()

    def test_action_named_diagnosis_on_routing_error(self, admin, superuser, rf, db):
        row = self._row(db)
        req = _req(rf, superuser)
        admin.message_user = mock.MagicMock()
        with mock.patch(
            "agents.llm.get_llm",
            side_effect=RuntimeError(
                "model 'x' requests the LiteLLM proxy but routing is "
                "unavailable (LITELLM_ENABLED=false or LITELLM_API_KEY "
                "missing/empty)"
            ),
        ), mock.patch("agents.llm.resolve_agent_model",
                      return_value=(row.model, "admin")):
            admin.run_model_test(req, [row])
        call = admin.message_user.call_args
        assert call.kwargs.get("level") == dj_messages.ERROR
        assert "routing unavailable in the web process" in str(call.args[1]), (
            "the operator must see the NAMED diagnosis, not a bare exception"
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
