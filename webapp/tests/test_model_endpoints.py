"""Model Endpoints registry + per-agent endpoint selection (admin UX wave).

Covers: runtime-id composition, the AgentModelConfig model mirror, the
provider-routing override in agents.llm, and the ModelEndpoint admin actions
(verify-against-allowlist, apply-to-all-agents).
"""
import urllib.error
from unittest import mock

from django.contrib import admin as django_admin
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase, override_settings
from model_bakery import baker
from scraper.admin import AgentModelConfigAdmin, ModelEndpointAdmin
from scraper.models import AgentModelConfig, ModelEndpoint


def _make_endpoint(**kw):
    kw.setdefault("name", f"ep-{ModelEndpoint.objects.count()}")
    kw.setdefault("model_name", "prov/model-1")
    return baker.make(ModelEndpoint, **kw)


def _make_config(**kw):
    # The 10 agent rows are seeded by migration 0052 (agent is unique) —
    # tests reconfigure those rows instead of creating new ones.
    agent = kw.pop("agent")
    row, _ = AgentModelConfig.objects.get_or_create(agent=agent)
    for field, value in kw.items():
        setattr(row, field, value)
    if kw:
        row.save()
    return row


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestModelEndpointModel(TestCase):
    def test_runtime_model_composition(self):
        ep = _make_endpoint(
            model_name="deepseek/deepseek-v4.1-flash-1017"
        )
        self.assertEqual(
            ep.runtime_model,
            "litellm/deepseek/deepseek-v4.1-flash-1017",
        )

    def test_runtime_model_uses_first_configured_prefix(self):
        ep = _make_endpoint(model_name="prov/model-1")
        with self.settings(LITELLM_MODEL_PREFIXES="openrouter/,litellm/"):
            self.assertEqual(ep.runtime_model, "openrouter/prov/model-1")

    def test_str_shows_name_and_runtime_id(self):
        ep = _make_endpoint(name="deepseek snapshot", model_name="prov/m")
        self.assertIn("deepseek snapshot", str(ep))
        self.assertIn("litellm/prov/m", str(ep))

    def test_clean_strips_trailing_slash_from_base_url(self):
        ep = _make_endpoint(base_url="https://alt.example/v1/")
        ep.clean()
        self.assertEqual(ep.base_url, "https://alt.example/v1")

    def test_clean_rejects_prefixed_model_name(self):
        ep = _make_endpoint(model_name="litellm/prov/m")
        with self.assertRaises(ValidationError):
            ep.clean()

    def test_clean_rejects_whitespace_in_model_name(self):
        ep = _make_endpoint(model_name="prov/model 1")
        with self.assertRaises(ValidationError):
            ep.clean()

    def test_save_refreshes_mirrors_on_linked_rows(self):
        ep = _make_endpoint(model_name="prov/model-1")
        cfg = _make_config(agent="code-writer", endpoint=ep, enabled=True)
        self.assertEqual(cfg.model, "litellm/prov/model-1")

        ep.model_name = "prov/model-2"
        ep.save()
        cfg.refresh_from_db()
        self.assertEqual(cfg.model, "litellm/prov/model-2")


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestAgentModelConfigEndpoint(TestCase):
    def test_save_mirrors_from_endpoint(self):
        ep = _make_endpoint(model_name="prov/model-1")
        cfg = _make_config(agent="code-tester", model="whatever", enabled=True)
        cfg.endpoint = ep
        cfg.save()
        self.assertEqual(cfg.model, "litellm/prov/model-1")

    def test_manual_model_untouched_without_endpoint(self):
        cfg = _make_config(agent="cleanup", model="glm-5-turbo", enabled=True)
        cfg.save()
        self.assertEqual(cfg.model, "glm-5-turbo")

    def test_endpoint_deletion_falls_back_to_last_mirrored_string(self):
        ep = _make_endpoint(model_name="prov/model-1")
        cfg = _make_config(agent="skill-learner", endpoint=ep, enabled=True)
        ep.delete()
        cfg.refresh_from_db()
        self.assertIsNone(cfg.endpoint)
        self.assertEqual(cfg.model, "litellm/prov/model-1")

    def test_resolver_returns_admin_source_for_endpoint_row(self):
        # The pipeline seam (resolve_agent_model) must be unchanged: the
        # mirrored string is what it reads, source stays "admin".
        from agents.llm import resolve_agent_model

        ep = _make_endpoint(model_name="prov/model-1")
        _make_config(agent="site-analyzer", endpoint=ep, enabled=True)
        model, source = resolve_agent_model("site-analyzer")
        self.assertEqual((model, source), ("litellm/prov/model-1", "admin"))


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestEndpointAwareProvider(TestCase):
    def _provider_for(self, model):
        from agents.llm import _provider_for

        return _provider_for(model)

    def test_registered_endpoint_base_url_wins(self):
        _make_endpoint(
            model_name="prov/model-1", base_url="https://alt.example/v1/"
        )
        base, key, name = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://alt.example/v1")
        self.assertEqual(key, "test-key")
        self.assertEqual(name, "prov/model-1")

    def test_blank_base_url_falls_back_to_global_proxy(self):
        _make_endpoint(model_name="prov/model-1", base_url="")
        base, _, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://proxy.example/v1")

    def test_inactive_endpoint_ignored(self):
        _make_endpoint(
            model_name="prov/model-1",
            base_url="https://alt.example/v1",
            is_active=False,
        )
        base, _, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://proxy.example/v1")

    def test_unregistered_model_uses_global_proxy(self):
        base, _, _ = self._provider_for("litellm/other/model")
        self.assertEqual(base, "https://proxy.example/v1")

    def test_registry_failure_degrades_to_global_proxy(self):
        with mock.patch(
            "scraper.models.ModelEndpoint.objects.filter",
            side_effect=RuntimeError("db down"),
        ):
            base, _, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://proxy.example/v1")


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestEndpointAdminActions(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.admin = ModelEndpointAdmin(ModelEndpoint, django_admin.site)
        self.request = self.factory.post("/admin/scraper/modelendpoint/")

    def _run_verify(self, ep, urlopen_impl):
        with mock.patch(
            "scraper.admin.urllib.request.urlopen", urlopen_impl
        ):
            with mock.patch.object(self.admin, "message_user"):
                self.admin.verify_selected(
                    self.request, ModelEndpoint.objects.filter(pk=ep.pk)
                )
        ep.refresh_from_db()

    def test_verify_in_allowlist(self):
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"data": [{"id": "prov/model-1"}, {"id": "other"}]}'

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["auth"] = req.headers.get("Authorization")
            return FakeResp()

        ep = _make_endpoint(
            model_name="prov/model-1", base_url="https://alt.example/v1"
        )
        self._run_verify(ep, fake_urlopen)
        self.assertTrue(ep.verify_ok)
        self.assertIsNotNone(ep.verified_at)
        self.assertIn("allowlist", ep.verify_detail)
        self.assertEqual(captured["url"], "https://alt.example/v1/models")
        self.assertEqual(captured["auth"], "Bearer test-key")

    def test_verify_not_in_allowlist(self):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"data": [{"id": "something-else"}]}'

        ep = _make_endpoint(model_name="prov/model-1")
        self._run_verify(ep, lambda req, timeout=None: FakeResp())
        self.assertFalse(ep.verify_ok)
        self.assertIn("NOT in allowlist", ep.verify_detail)

    def test_verify_fetch_failure_records_class_only(self):
        ep = _make_endpoint(model_name="prov/model-1")

        def boom(req, timeout=None):
            raise urllib.error.URLError("secret-host_unreachable")

        self._run_verify(ep, boom)
        self.assertFalse(ep.verify_ok)
        self.assertEqual(ep.verify_detail, "fetch failed: URLError")
        self.assertNotIn("secret-host", ep.verify_detail)

    def test_apply_to_all_agents(self):
        ep = _make_endpoint(model_name="prov/model-1")
        cfg1 = _make_config(agent="code-writer", model="old", enabled=True)
        cfg2 = _make_config(agent="cleanup", model="old", enabled=False)
        with mock.patch.object(self.admin, "message_user") as msg:
            self.admin.apply_to_all_agents(
                self.request, ModelEndpoint.objects.filter(pk=ep.pk)
            )
        cfg1.refresh_from_db()
        cfg2.refresh_from_db()
        self.assertEqual(cfg1.endpoint, ep)
        self.assertEqual(cfg2.endpoint, ep)
        self.assertEqual(cfg1.model, "litellm/prov/model-1")
        self.assertEqual(cfg2.model, "litellm/prov/model-1")
        self.assertTrue(cfg1.enabled)
        self.assertFalse(cfg2.enabled)  # enabled flags untouched
        msg.assert_called_once()

    def test_apply_requires_single_selection(self):
        _make_endpoint(model_name="prov/a")
        _make_endpoint(model_name="prov/b")
        cfg = _make_config(agent="code-writer", model="old", enabled=True)
        with mock.patch.object(self.admin, "message_user") as msg:
            self.admin.apply_to_all_agents(
                self.request, ModelEndpoint.objects.all()
            )
        cfg.refresh_from_db()
        self.assertEqual(cfg.model, "old")
        self.assertIsNone(cfg.endpoint)
        levels = [c.kwargs.get("level") for c in msg.call_args_list]
        self.assertIn(messages.ERROR, levels)


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestAgentModelConfigAdminForm(TestCase):
    def test_endpoint_dropdown_offers_active_endpoints(self):
        ep = _make_endpoint()
        admin = AgentModelConfigAdmin(AgentModelConfig, django_admin.site)
        request = RequestFactory().post("/admin/")
        request.user = get_user_model().objects.create_superuser(
            "formtest", "formtest@example.com", "pw"
        )
        form_cls = admin.get_form(request)
        qs = form_cls.base_fields["endpoint"].queryset
        self.assertIn(ep, qs)
        self.assertEqual(
            form_cls.base_fields["endpoint"].empty_label,
            "(manual model string)",
        )

    def test_endpoint_is_inline_editable_on_changelist(self):
        # The UX the wave ships: flip agents between models from the LIST
        # view (renders a <select> per row), not by typing raw ids.
        self.assertIn("endpoint", AgentModelConfigAdmin.list_display)
        self.assertIn("endpoint", AgentModelConfigAdmin.list_editable)

    def test_model_field_stays_display_only_on_changelist(self):
        # The model string is a mirror of endpoint.runtime_model when an
        # endpoint is linked — editing it inline puts a second wide widget
        # in the row, overlapping the endpoint select (user-reported).
        self.assertNotIn("model", AgentModelConfigAdmin.list_editable)

    def test_changelist_endpoint_labels_use_endpoint_name(self):
        # Select options must show the short endpoint name, not __str__
        # ("name → runtime_model"), which overflows the 220px cell. The
        # changelist formset builds fields via formfield_callback, so the
        # real seam is formfield_for_foreignkey — assert through
        # get_changelist_formset, not get_changelist_form.
        ep = _make_endpoint(name="deepseek snapshot", model_name="prov/m")
        admin = AgentModelConfigAdmin(AgentModelConfig, django_admin.site)
        request = RequestFactory().post("/admin/")
        request.user = get_user_model().objects.create_superuser(
            "clformtest", "clformtest@example.com", "pw"
        )
        formset_cls = admin.get_changelist_formset(request)
        field = formset_cls.form.base_fields["endpoint"]
        self.assertEqual(field.label_from_instance(ep), "deepseek snapshot")
