"""Endpoints registry (URL + key-env) with models under them — litellm-style.

User model: an "endpoint" is a CONNECTION (name + base URL + which env var
holds its API key), and models are registered UNDER an endpoint; the agent
dropdown picks a registered model, which carries its endpoint with it.

Covers: Endpoint/EndpointModel composition + the AgentModelConfig mirror,
the endpoint-aware routing seam in agents.llm (base_url AND per-endpoint
key env), and the admin actions (verify with per-endpoint key resolution,
apply-to-all-agents at the model level).
"""
import urllib.error
from unittest import mock

from django.contrib import admin as django_admin
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase, override_settings
from model_bakery import baker
from scraper.admin import AgentModelConfigAdmin, EndpointAdmin, EndpointModelAdmin
from scraper.models import AgentModelConfig, Endpoint, EndpointModel


def _make_endpoint(**kw):
    kw.setdefault("name", f"ep-{Endpoint.objects.count()}")
    return baker.make(Endpoint, **kw)


def _make_model(**kw):
    kw.setdefault("model_name", "prov/model-1")
    return baker.make(EndpointModel, **kw)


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
class TestEndpointModels(TestCase):
    def test_runtime_model_composition(self):
        em = _make_model(model_name="deepseek/deepseek-v4.1-flash-1017")
        self.assertEqual(
            em.runtime_model,
            "litellm/deepseek/deepseek-v4.1-flash-1017",
        )

    def test_runtime_model_uses_first_configured_prefix(self):
        em = _make_model()
        with self.settings(LITELLM_MODEL_PREFIXES="openrouter/,litellm/"):
            self.assertEqual(em.runtime_model, "openrouter/prov/model-1")

    def test_str_prefers_display_name_and_names_the_endpoint(self):
        ep = _make_endpoint(name="litellm proxy")
        em = _make_model(
            endpoint=ep, model_name="prov/m", display_name="deepseek snapshot"
        )
        self.assertEqual(str(em), "deepseek snapshot @ litellm proxy")
        em.display_name = ""
        self.assertEqual(str(em), "prov/m @ litellm proxy")

    def test_endpoint_clean_strips_trailing_slash(self):
        ep = _make_endpoint(base_url="https://alt.example/v1/")
        ep.clean()
        self.assertEqual(ep.base_url, "https://alt.example/v1")

    def test_endpoint_clean_rejects_whitespace_in_key_env(self):
        ep = _make_endpoint(api_key_env="ZAI API KEY")
        with self.assertRaises(ValidationError):
            ep.clean()

    def test_model_clean_rejects_prefixed_model_name(self):
        em = _make_model(model_name="litellm/prov/m")
        with self.assertRaises(ValidationError):
            em.clean()

    def test_model_clean_rejects_whitespace_in_model_name(self):
        em = _make_model(model_name="prov/model 1")
        with self.assertRaises(ValidationError):
            em.clean()

    def test_model_save_refreshes_mirrors_on_linked_rows(self):
        em = _make_model(model_name="prov/model-1")
        cfg = _make_config(agent="code-writer", model_ref=em, enabled=True)
        self.assertEqual(cfg.model, "litellm/prov/model-1")

        em.model_name = "prov/model-2"
        em.save()
        cfg.refresh_from_db()
        self.assertEqual(cfg.model, "litellm/prov/model-2")


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestAgentModelRef(TestCase):
    def test_save_mirrors_from_model_ref(self):
        em = _make_model(model_name="prov/model-1")
        cfg = _make_config(agent="code-tester", model="whatever", enabled=True)
        cfg.model_ref = em
        cfg.save()
        self.assertEqual(cfg.model, "litellm/prov/model-1")

    def test_manual_model_untouched_without_model_ref(self):
        cfg = _make_config(agent="cleanup", model="glm-5-turbo", enabled=True)
        cfg.save()
        self.assertEqual(cfg.model, "glm-5-turbo")

    def test_model_deletion_falls_back_to_last_mirrored_string(self):
        em = _make_model(model_name="prov/model-1")
        cfg = _make_config(agent="skill-learner", model_ref=em, enabled=True)
        em.delete()
        cfg.refresh_from_db()
        self.assertIsNone(cfg.model_ref)
        self.assertEqual(cfg.model, "litellm/prov/model-1")

    def test_resolver_returns_admin_source_for_linked_row(self):
        # The pipeline seam (resolve_agent_model) must be unchanged: the
        # mirrored string is what it reads, source stays "admin".
        from agents.llm import resolve_agent_model

        em = _make_model(model_name="prov/model-1")
        _make_config(agent="site-analyzer", model_ref=em, enabled=True)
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
        _make_model(
            model_name="prov/model-1",
            endpoint=_make_endpoint(base_url="https://alt.example/v1/"),
        )
        base, _, name = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://alt.example/v1")
        self.assertEqual(name, "prov/model-1")

    def test_endpoint_key_env_resolves_the_key(self):
        # Key resolution reads os.environ (arbitrary var names aren't Django
        # settings) — patch the env dict, NEVER rely on container env; a
        # bare override_settings leaked the real ZAI_API_KEY into test
        # output once already.
        _make_model(
            model_name="prov/model-1",
            endpoint=_make_endpoint(
                base_url="https://alt.example/v1", api_key_env="ZAI_API_KEY"
            ),
        )
        with mock.patch.dict(
            "os.environ", {"ZAI_API_KEY": "zai-key-value"}
        ):
            _, key, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(key, "zai-key-value")

    def test_blank_key_env_uses_global_litellm_key(self):
        _make_model(model_name="prov/model-1")
        _, key, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(key, "test-key")

    def test_missing_env_var_falls_back_to_global_key(self):
        _make_model(
            model_name="prov/model-1",
            endpoint=_make_endpoint(
                base_url="https://alt.example/v1", api_key_env="NOT_SET_VAR"
            ),
        )
        _, key, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(key, "test-key")

    def test_blank_base_url_falls_back_to_global_proxy(self):
        _make_model(model_name="prov/model-1")
        base, _, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://proxy.example/v1")

    def test_inactive_model_ignored(self):
        _make_model(
            model_name="prov/model-1",
            endpoint=_make_endpoint(base_url="https://alt.example/v1"),
            is_active=False,
        )
        base, _, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://proxy.example/v1")

    def test_inactive_endpoint_ignored(self):
        _make_model(
            model_name="prov/model-1",
            endpoint=_make_endpoint(
                base_url="https://alt.example/v1", is_active=False
            ),
        )
        base, _, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://proxy.example/v1")

    def test_unregistered_model_uses_global_proxy(self):
        base, _, _ = self._provider_for("litellm/other/model")
        self.assertEqual(base, "https://proxy.example/v1")

    def test_registry_failure_degrades_to_global_proxy(self):
        with mock.patch(
            "scraper.models.EndpointModel.objects.filter",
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
        self.admin = EndpointAdmin(Endpoint, django_admin.site)
        self.model_admin = EndpointModelAdmin(EndpointModel, django_admin.site)
        self.request = self.factory.post("/admin/scraper/endpoint/")

    def _run_verify(self, ep, urlopen_impl):
        with mock.patch(
            "scraper.admin.urllib.request.urlopen", urlopen_impl
        ):
            with mock.patch.object(self.admin, "message_user"):
                self.admin.verify_selected(
                    self.request, Endpoint.objects.filter(pk=ep.pk)
                )
        ep.refresh_from_db()

    def test_verify_counts_endpoint_models_in_allowlist(self):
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
            name="alt", base_url="https://alt.example/v1",
            api_key_env="ZAI_API_KEY",
        )
        _make_model(endpoint=ep, model_name="prov/model-1")
        # env-dict patch (not override_settings) — key resolution reads
        # os.environ, and the container's real key must never leak into
        # test output (it did once; see _provider_for test).
        with mock.patch.dict(
            "os.environ", {"ZAI_API_KEY": "zai-key-value"}
        ):
            self._run_verify(ep, fake_urlopen)
        self.assertTrue(ep.verify_ok)
        self.assertIsNotNone(ep.verified_at)
        self.assertIn("1/1 models", ep.verify_detail)
        # key resolved from the endpoint's env var, by NAME only in details
        self.assertEqual(captured["auth"], "Bearer zai-key-value")
        self.assertIn("ZAI_API_KEY", ep.verify_detail)
        self.assertNotIn("zai-key-value", ep.verify_detail)
        self.assertEqual(captured["url"], "https://alt.example/v1/models")

    def test_verify_not_in_allowlist(self):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"data": [{"id": "something-else"}]}'

        ep = _make_endpoint(name="proxy")
        _make_model(endpoint=ep, model_name="prov/model-1")
        self._run_verify(ep, lambda req, timeout=None: FakeResp())
        self.assertFalse(ep.verify_ok)
        self.assertIn("NOT in allowlist", ep.verify_detail)

    def test_verify_missing_env_var_is_flagged_by_name(self):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"data": [{"id": "prov/model-1"}]}'

        ep = _make_endpoint(name="alt", api_key_env="NOT_SET_VAR")
        _make_model(endpoint=ep, model_name="prov/model-1")
        self._run_verify(ep, lambda req, timeout=None: FakeResp())
        self.assertTrue(ep.verify_ok)
        self.assertIn("NOT_SET_VAR not set", ep.verify_detail)

    def test_verify_fetch_failure_records_class_only(self):
        ep = _make_endpoint(name="proxy")
        _make_model(endpoint=ep, model_name="prov/model-1")

        def boom(req, timeout=None):
            raise urllib.error.URLError("secret-host_unreachable")

        self._run_verify(ep, boom)
        self.assertFalse(ep.verify_ok)
        self.assertEqual(ep.verify_detail, "fetch failed: URLError")
        self.assertNotIn("secret-host", ep.verify_detail)

    def test_apply_to_all_agents_sets_model_ref(self):
        em = _make_model(model_name="prov/model-1")
        cfg1 = _make_config(agent="code-writer", model="old", enabled=True)
        cfg2 = _make_config(agent="cleanup", model="old", enabled=False)
        with mock.patch.object(self.model_admin, "message_user") as msg:
            self.model_admin.apply_to_all_agents(
                self.request, EndpointModel.objects.filter(pk=em.pk)
            )
        cfg1.refresh_from_db()
        cfg2.refresh_from_db()
        self.assertEqual(cfg1.model_ref, em)
        self.assertEqual(cfg2.model_ref, em)
        self.assertEqual(cfg1.model, "litellm/prov/model-1")
        self.assertEqual(cfg2.model, "litellm/prov/model-1")
        self.assertTrue(cfg1.enabled)
        self.assertFalse(cfg2.enabled)  # enabled flags untouched
        msg.assert_called_once()

    def test_apply_requires_single_selection(self):
        _make_model(model_name="prov/a")
        _make_model(model_name="prov/b")
        cfg = _make_config(agent="code-writer", model="old", enabled=True)
        with mock.patch.object(self.model_admin, "message_user") as msg:
            self.model_admin.apply_to_all_agents(
                self.request, EndpointModel.objects.all()
            )
        cfg.refresh_from_db()
        self.assertEqual(cfg.model, "old")
        self.assertIsNone(cfg.model_ref)
        levels = [c.kwargs.get("level") for c in msg.call_args_list]
        self.assertIn(messages.ERROR, levels)


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestAgentModelConfigAdminForm(TestCase):
    def test_model_dropdown_offers_active_endpoint_models(self):
        em = _make_model()
        admin = AgentModelConfigAdmin(AgentModelConfig, django_admin.site)
        request = RequestFactory().post("/admin/")
        request.user = get_user_model().objects.create_superuser(
            "formtest", "formtest@example.com", "pw"
        )
        form_cls = admin.get_form(request)
        qs = form_cls.base_fields["model_ref"].queryset
        self.assertIn(em, qs)
        self.assertEqual(
            form_cls.base_fields["model_ref"].empty_label,
            "(manual model string)",
        )

    def test_model_is_inline_editable_on_changelist(self):
        # The UX the wave ships: flip agents between registered models from
        # the LIST view (renders a <select> per row), not by typing raw ids.
        self.assertIn("model_ref", AgentModelConfigAdmin.list_display)
        self.assertIn("model_ref", AgentModelConfigAdmin.list_editable)
        self.assertNotIn("model", AgentModelConfigAdmin.list_editable)

    def test_changelist_labels_are_short(self):
        # Select options must stay compact ("name @ endpoint") — long labels
        # overflow the theme's 220px cells. Assert through
        # get_changelist_formset: the changelist formset builds fields via
        # formfield_callback, so get_changelist_form's base_fields is a
        # dead seam (caught live in the 2026-10-20 UI fix).
        ep = _make_endpoint(name="litellm proxy")
        em = _make_model(
            endpoint=ep, model_name="prov/m", display_name="deepseek snapshot"
        )
        admin = AgentModelConfigAdmin(AgentModelConfig, django_admin.site)
        request = RequestFactory().post("/admin/")
        request.user = get_user_model().objects.create_superuser(
            "clformtest", "clformtest@example.com", "pw"
        )
        formset_cls = admin.get_changelist_formset(request)
        field = formset_cls.form.base_fields["model_ref"]
        self.assertEqual(str(em), "deepseek snapshot @ litellm proxy")
        self.assertEqual(field.label_from_instance(em), str(em))
