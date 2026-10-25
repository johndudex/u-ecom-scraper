"""Model Config registry — the /intake admin section (2026-10-20 reshape).

User shape (the spec, verbatim in spirit): three flat things —
1. Models: model id + its OWN URL (REQUIRED — there is no default/global
   endpoint a blank URL falls back to) + optional credential + Test buttons
2. Agent Model Config: each agent picks a model from (1)
3. Model Credentials: per-provider keys, encrypted at rest (Fernet, key from
   the MODEL_CONFIG_ENCRYPTION_KEY env var), optionally attached to (1).

The Django admin endpoint pages were removed — /intake is the only UI.
"""
import json
import urllib.error
from unittest import mock

from cryptography.fernet import Fernet, InvalidToken
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from model_bakery import baker
from scraper.crypto import EncryptionNotConfigured, decrypt_secret, encrypt_secret
from scraper.models import AgentModelConfig, ModelConfig, ModelCredential

KEY_ENV = "MODEL_CONFIG_ENCRYPTION_KEY"

# ONE key for the whole module: tokens created under any _env_key() context
# decrypt under any other (a fresh key per call made create+decrypt diverge).
TEST_FERNET_KEY = Fernet.generate_key().decode()


def _env_key():
    return mock.patch.dict("os.environ", {KEY_ENV: TEST_FERNET_KEY})


def _make_credential(**kw):
    kw.setdefault("name", f"cred-{ModelCredential.objects.count()}")
    # Encrypt under the module's test key so tokens created here decrypt in
    # any _env_key() context (mock.patch.dict nests; same value inside).
    with _env_key():
        token, hint = encrypt_secret("sk-test-1234567890")
    kw.setdefault("encrypted_key", token)
    kw.setdefault("key_hint", hint)
    return baker.make(ModelCredential, **kw)


def _make_model_config(**kw):
    kw.setdefault("name", f"model-{ModelConfig.objects.count()}")
    kw.setdefault("model_id", "prov/model-1")
    # Realistic default URL — every row must name its endpoint (blank is
    # only ever used deliberately, to exercise the legacy/defensive paths).
    kw.setdefault("base_url", "https://models.example/v1")
    return baker.make(ModelConfig, **kw)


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


class TestCrypto(TestCase):
    """Fernet-at-rest credentials; the key lives in MODEL_CONFIG_ENCRYPTION_KEY."""

    def test_roundtrip(self):
        with _env_key():
            token, _ = encrypt_secret("sk-some-key")
            self.assertEqual(decrypt_secret(token), "sk-some-key")

    def test_hint_is_last4_only(self):
        with _env_key():
            _, hint = encrypt_secret("sk-1234567890")
        self.assertEqual(hint, "…7890")
        self.assertNotIn("1234567890", hint)

    def test_same_plaintext_different_tokens(self):
        with _env_key():
            t1, _ = encrypt_secret("sk-same")
            t2, _ = encrypt_secret("sk-same")
        self.assertNotEqual(t1, t2)  # random IV — never a reversible label

    def test_unset_env_is_fail_closed(self):
        env = {k: v for k, v in __import__("os").environ.items() if k != KEY_ENV}
        with mock.patch.dict("os.environ", env, clear=True):
            with self.assertRaisesMessage(
                EncryptionNotConfigured, KEY_ENV
            ):
                encrypt_secret("sk-x")

    def test_garbage_env_value_is_fail_closed(self):
        with mock.patch.dict("os.environ", {KEY_ENV: "not-a-fernet-key"}):
            with self.assertRaises(EncryptionNotConfigured):
                encrypt_secret("sk-x")

    def test_decrypt_garbage_raises_invalidtoken(self):
        with _env_key():
            with self.assertRaises(InvalidToken):
                decrypt_secret(b"garbage-bytes")


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestModelConfigModels(TestCase):
    def test_base_url_is_required(self):
        # "There is no default url" — a model row MUST name the endpoint it
        # is called at. Blank is a validation error, never a proxy fallback.
        mc = _make_model_config(base_url="")
        with self.assertRaises(ValidationError):
            mc.full_clean()

    def test_runtime_model_is_always_the_bare_id(self):
        # The runtime string is the model_id verbatim — no routing prefix is
        # ever prepended; the row's own URL does the routing.
        mc = _make_model_config(
            model_id="openrouter/z-ai/glm-5.3-flash",
            base_url="https://proxy.example/v1",
        )
        self.assertEqual(
            mc.runtime_model, "openrouter/z-ai/glm-5.3-flash"
        )

    def test_clean_strips_trailing_slash_from_base_url(self):
        mc = _make_model_config(base_url="https://alt.example/v1/")
        mc.clean()
        self.assertEqual(mc.base_url, "https://alt.example/v1")

    def test_clean_rejects_whitespace_in_model_id(self):
        mc = _make_model_config(model_id="prov/model 1")
        with self.assertRaises(ValidationError):
            mc.clean()

    def test_clean_rejects_internal_prefix_in_model_id(self):
        # "litellm/" is the pipeline's reserved routing marker (legacy
        # mirrored strings start with it) — never part of a real model id.
        mc = _make_model_config(model_id="litellm/prov/m")
        with self.assertRaises(ValidationError):
            mc.clean()

    def test_model_save_refreshes_mirrors_on_linked_rows(self):
        mc = _make_model_config(base_url="https://proxy.example/v1")
        cfg = _make_config(agent="code-writer", model_ref=mc, enabled=True)
        self.assertEqual(cfg.model, "prov/model-1")

        mc.model_id = "prov/model-2"
        mc.save()
        cfg.refresh_from_db()
        self.assertEqual(cfg.model, "prov/model-2")


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestAgentModelRef(TestCase):
    def test_save_mirrors_from_model_ref(self):
        mc = _make_model_config(
            model_id="glm-5.3", base_url="https://direct.example/v1"
        )
        cfg = _make_config(agent="code-tester", model="whatever", enabled=True)
        cfg.model_ref = mc
        cfg.save()
        self.assertEqual(cfg.model, "glm-5.3")

    def test_manual_model_untouched_without_model_ref(self):
        cfg = _make_config(agent="cleanup", model="glm-5-turbo", enabled=True)
        cfg.save()
        self.assertEqual(cfg.model, "glm-5-turbo")

    def test_model_deletion_falls_back_to_last_mirrored_string(self):
        mc = _make_model_config(base_url="https://proxy.example/v1")
        cfg = _make_config(agent="skill-learner", model_ref=mc, enabled=True)
        mc.delete()
        cfg.refresh_from_db()
        self.assertIsNone(cfg.model_ref)
        self.assertEqual(cfg.model, "prov/model-1")

    def test_resolver_returns_admin_source_for_linked_row(self):
        # The pipeline seam (resolve_agent_model) must be unchanged: the
        # mirrored string is what it reads, source stays "admin".
        from agents.llm import resolve_agent_model

        mc = _make_model_config(base_url="https://proxy.example/v1")
        _make_config(agent="site-analyzer", model_ref=mc, enabled=True)
        model, source = resolve_agent_model("site-analyzer")
        self.assertEqual((model, source), ("prov/model-1", "admin"))


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
    ZAI_API_KEY="test-zai-key",
)
class TestModelAwareProvider(TestCase):
    """The routing seam: registry rows override (base_url, api_key) — a
    registry row with an UNREADABLE key degrades to the global key, never an
    exception (routing must not go down over config). The no-global-proxy
    reshape changed exactly one branch: a matched URL'd row with NO
    credential gets the env LITELLM_API_KEY (its URL+key must pair), NOT the
    Z.AI branch key the generic fallback used to hand out. Legacy shapes
    below (blank-URL rows matched by 'litellm/…' strings) keep behaving
    exactly as before — pre-0054 agent rows still carry such mirrored
    strings until each site is re-saved."""

    def _provider_for(self, model):
        from agents.llm import _provider_for

        return _provider_for(model)

    def test_direct_row_uses_its_own_url_and_key(self):
        cred = _make_credential()
        with _env_key():
            _make_model_config(
                model_id="glm-5.3",
                base_url="https://direct.example/v1",
                credential=cred,
            )
            base, key, name = self._provider_for("glm-5.3")
        self.assertEqual((base, key, name), (
            "https://direct.example/v1", "sk-test-1234567890", "glm-5.3",
        ))

    def test_legacy_blank_url_row_still_resolves_via_env(self):
        # Legacy shape: a blank-URL row (pre-0054, ORM-saved) matched by its
        # prefixed string returns no URL → the env fallback routes it, same
        # as before the reshape.
        _make_model_config(model_id="prov/model-1", base_url="")
        base, _, name = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://proxy.example/v1")
        self.assertEqual(name, "prov/model-1")

    def test_legacy_row_credential_overrides_key(self):
        cred = _make_credential()
        with _env_key():
            _make_model_config(model_id="prov/model-1", base_url="", credential=cred)
            _, key, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(key, "sk-test-1234567890")

    def test_row_without_credential_uses_global_key(self):
        # Credential stays OPTIONAL — the env LITELLM_API_KEY fallback is
        # deliberate (the user objected to the URL default, not the key's).
        _make_model_config(model_id="prov/model-1")
        _, key, _ = self._provider_for("prov/model-1")
        self.assertEqual(key, "test-key")

    def test_unknown_bare_model_still_routes_to_zai(self):
        # Legacy branch unchanged: unregistered bare ids go to Z.AI.
        base, _, name = self._provider_for("glm-5-turbo")
        self.assertEqual(
            base, "https://api.z.ai/api/coding/paas/v4/"
        )
        self.assertEqual(name, "glm-5-turbo")

    def test_inactive_model_ignored(self):
        _make_model_config(
            model_id="glm-5.3", base_url="https://direct.example/v1",
            is_active=False,
        )
        base, _, _ = self._provider_for("glm-5.3")
        self.assertEqual(base, "https://api.z.ai/api/coding/paas/v4/")

    def test_unregistered_prefixed_model_uses_global_proxy(self):
        base, _, _ = self._provider_for("litellm/other/model")
        self.assertEqual(base, "https://proxy.example/v1")

    def test_registry_failure_degrades_to_global_proxy(self):
        with mock.patch(
            "scraper.models.ModelConfig.objects.filter",
            side_effect=RuntimeError("db down"),
        ):
            base, _, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(base, "https://proxy.example/v1")

    def test_unreadable_credential_key_degrades_to_global_key(self):
        # A tampered/rotated-away encryption key must NOT take routing down.
        cred = _make_credential(encrypted_key=b"tampered-token")
        _make_model_config(model_id="prov/model-1", base_url="", credential=cred)
        with _env_key():
            _, key, _ = self._provider_for("litellm/prov/model-1")
        self.assertEqual(key, "test-key")


def _superuser():
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create_superuser(
        "mc-admin", "mc-admin@example.com", "pw"
    )


class FakeResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._payload


@override_settings(
    LITELLM_API_KEY="test-key",
    LITELLM_BASE_URL="https://proxy.example/v1",
)
class TestModelConfigApi(TestCase):
    """The /intake section backend: superuser + AJAX gated, every mutation
    re-renders the panel, key material NEVER appears in any response."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = _superuser()

    def _req(self, method, url_name, data=None, user=None, ajax=True, **rev):
        from scraper.api import model_config as api_mc

        url = reverse(f"intake_model_config_{url_name}")
        request = getattr(self.factory, method)(url, data or {})
        request.user = user or self.user
        if ajax:
            request.headers = {"x-requested-with": "XMLHttpRequest"}
        return getattr(api_mc, url_name)(request)

    def test_endpoints_refuse_non_superuser(self):
        pleb = get_user_model().objects.create_user("pleb", "p@e.com", "pw")
        for method, name in [
            ("get", "panel"),
            ("post", "model_save"),
            ("post", "model_delete"),
            ("post", "model_test"),
            ("post", "credential_save"),
            ("post", "credential_delete"),
            ("post", "agent_save"),
            ("post", "fetch_models"),
        ]:
            with self.subTest(name):
                resp = self._req(method, name, user=pleb)
                self.assertEqual(resp.status_code, 403)

    def test_endpoints_require_ajax(self):
        resp = self._req("get", "panel", ajax=False)
        self.assertEqual(resp.status_code, 400)

    def test_endpoint_hints_known_urls_first(self):
        """URL picker hints: global LiteLLM proxy first, then ZAI direct;
        trailing slashes stripped."""
        from scraper.api import model_config as api_mc

        with override_settings(
            LITELLM_BASE_URL="https://proxy.example/v1/",
            ZAI_BASE_URL="https://zai.example/v4/",
        ):
            hints = api_mc._panel_context()["mc_endpoint_hints"]
        self.assertEqual(hints, ["https://proxy.example/v1", "https://zai.example/v4"])

    def test_endpoint_hints_dedupe_and_skip_blank(self):
        from scraper.api import model_config as api_mc

        with override_settings(
            LITELLM_BASE_URL="https://same.example/v1", ZAI_BASE_URL=""
        ):
            hints = api_mc._panel_context()["mc_endpoint_hints"]
        self.assertEqual(hints, ["https://same.example/v1"])

    def test_payload_includes_agents_for_client_summary(self):
        """The header summary (N models · N active · N agents routed) is
        computed client-side after every fragment swap — so the json_script
        payload must carry the agents, not just the tables."""
        from scraper.api.model_config import _panel_context

        _make_config(agent="code-writer", model_ref=None, enabled=True)
        ctx = _panel_context()
        self.assertIn("agents", ctx["mc_payload"])
        # Migration 0052 seeds ALL agent rows, ordered by agent name — look
        # the row up, never assume position.
        row = next(
            a for a in ctx["mc_payload"]["agents"]
            if a["agent"] == "code-writer"
        )
        self.assertIs(row["enabled"], True)

    def test_page_carries_endpoint_datalist(self):
        """The endpoint picker moved into the add-model modal (page chrome),
        so the datalist renders on the page, not in the fragment."""
        from scraper.api import model_config as api_mc

        with override_settings(
            LITELLM_BASE_URL="https://proxy.example/v1",
            ZAI_BASE_URL="https://zai.example/v4",
        ):
            request = self.factory.get("/model-config/")
            request.user = self.user
            body = api_mc.page(request).content.decode()
        self.assertIn('list="mc-endpoints"', body)
        self.assertIn("https://proxy.example/v1", body)
        self.assertIn("https://zai.example/v4", body)

    def test_panel_renders_rows_but_never_the_key(self):
        cred = _make_credential(name="zai main")
        _make_model_config(name="GLM direct", credential=cred)
        _make_config(agent="code-writer", model_ref=None, enabled=False)
        resp = self._req("get", "panel")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("GLM direct", body)
        self.assertIn("…7890", body)          # masked hint visible
        self.assertNotIn("sk-test-1234567890", body)  # plaintext never

    def test_model_save_create_update(self):
        resp = self._req("post", "model_save", {
            "name": "GLM proxy", "model_id": "openrouter/z-ai/glm-5.3-flash",
            "base_url": "https://proxy.example/v1",
            "credential": "", "is_active": "true",
        })
        self.assertEqual(resp.status_code, 200)
        mc = ModelConfig.objects.get(name="GLM proxy")
        # The runtime string is the id verbatim — the row's URL routes it.
        self.assertEqual(mc.runtime_model, "openrouter/z-ai/glm-5.3-flash")

        resp = self._req("post", "model_save", {
            "id": str(mc.pk), "name": "GLM renamed",
            "model_id": "openrouter/z-ai/glm-5.3-flash",
            "base_url": "https://proxy.example/v1",
            "credential": "", "is_active": "true",
        })
        self.assertEqual(resp.status_code, 200)
        mc.refresh_from_db()
        self.assertEqual(mc.name, "GLM renamed")
        self.assertEqual(ModelConfig.objects.count(), 1)

    def test_model_save_blank_url_rejected(self):
        resp = self._req("post", "model_save", {
            "name": "no url", "model_id": "prov/m", "base_url": "",
            "credential": "", "is_active": "true",
        })
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(ModelConfig.objects.exists())

    def test_model_save_rejects_prefixed_id(self):
        resp = self._req("post", "model_save", {
            "name": "bad", "model_id": "litellm/prov/m",
            "base_url": "https://proxy.example/v1",
            "credential": "", "is_active": "true",
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("prefix", json.loads(resp.content)["error"])
        self.assertFalse(ModelConfig.objects.exists())

    def test_model_delete(self):
        mc = _make_model_config()
        resp = self._req("post", "model_delete", {"id": str(mc.pk)})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(ModelConfig.objects.exists())

    def test_credential_save_never_echoes_key(self):
        with _env_key():
            resp = self._req("post", "credential_save", {
                "name": "zai main", "provider": "zai", "key": "sk-live-9999",
            })
        self.assertEqual(resp.status_code, 200)
        cred = ModelCredential.objects.get(name="zai main")
        self.assertEqual(cred.key_hint, "…9999")
        self.assertNotIn(b"sk-live-9999", bytes(cred.encrypted_key))
        self.assertNotIn(b"sk-live-9999", resp.content)

    def test_credential_save_blank_key_keeps_existing(self):
        with _env_key():
            resp = self._req("post", "credential_save", {
                "name": "c1", "provider": "", "key": "sk-first-0001",
            })
            cred = ModelCredential.objects.get(name="c1")
            original = bytes(cred.encrypted_key)
            resp = self._req("post", "credential_save", {
                "id": str(cred.pk), "name": "c1 renamed",
                "provider": "zai", "key": "",
            })
        self.assertEqual(resp.status_code, 200)
        cred.refresh_from_db()
        self.assertEqual(bytes(cred.encrypted_key), original)
        self.assertEqual(cred.name, "c1 renamed")

    def test_credential_save_without_encryption_configured(self):
        env = {k: v for k, v in __import__("os").environ.items() if k != KEY_ENV}
        with mock.patch.dict("os.environ", env, clear=True):
            resp = self._req("post", "credential_save", {
                "name": "c2", "provider": "", "key": "sk-x",
            })
        self.assertEqual(resp.status_code, 503)
        self.assertIn(KEY_ENV, json.loads(resp.content)["error"])

    def test_credential_delete_nulls_model_refs(self):
        cred = _make_credential()
        mc = _make_model_config(credential=cred)
        resp = self._req("post", "credential_delete", {"id": str(cred.pk)})
        self.assertEqual(resp.status_code, 200)
        mc.refresh_from_db()
        self.assertIsNone(mc.credential)

    def test_agent_save_mirrors_and_clears(self):
        mc = _make_model_config(base_url="https://proxy.example/v1")
        resp = self._req("post", "agent_save", {
            "agent": "code-writer", "model_ref": str(mc.pk), "enabled": "true",
        })
        self.assertEqual(resp.status_code, 200)
        cfg = AgentModelConfig.objects.get(agent="code-writer")
        self.assertEqual(cfg.model, "prov/model-1")
        self.assertTrue(cfg.enabled)

        resp = self._req("post", "agent_save", {
            "agent": "code-writer", "model_ref": "", "enabled": "",
        })
        self.assertEqual(resp.status_code, 200)
        cfg.refresh_from_db()
        self.assertIsNone(cfg.model_ref)
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.model, "prov/model-1")  # manual fallback

    def test_agent_save_unknown_agent_rejected(self):
        resp = self._req("post", "agent_save", {
            "agent": "not-an-agent", "model_ref": "", "enabled": "true",
        })
        self.assertEqual(resp.status_code, 404)

    def test_model_test_call_ok(self):
        mc = _make_model_config(base_url="https://prov.example/v1")

        def fake_urlopen(req, timeout=None):
            return FakeResp(
                b'{"choices": [{"message": {"content": "pong"}}]}'
            )

        with mock.patch("scraper.api.model_config.urlopen", fake_urlopen):
            resp = self._req("post", "model_test", {
                "id": str(mc.pk), "kind": "call",
            })
        self.assertEqual(resp.status_code, 200)
        mc.refresh_from_db()
        result = mc.last_tests["call"]
        self.assertTrue(result["ok"])
        self.assertIn("200", result["detail"])

    def test_model_test_blank_url_does_not_fall_back_to_env(self):
        # Even for a legacy blank-URL row the Test button must NOT silently
        # fire at the env's global endpoint — it reports the missing URL.
        # (If urlopen IS reached the fake makes the row look healthy, so the
        # assertFalse fails loudly in the red phase.)
        mc = _make_model_config(base_url="")
        with mock.patch(
            "scraper.api.model_config.urlopen",
            return_value=FakeResp(b'{"choices": [{"message": {"content": "x"}}]}'),
        ):
            resp = self._req("post", "model_test", {
                "id": str(mc.pk), "kind": "call",
            })
        self.assertEqual(resp.status_code, 200)
        mc.refresh_from_db()
        result = mc.last_tests["call"]
        self.assertFalse(result["ok"])
        self.assertIn("no base URL", result["detail"])

    def test_model_test_models_allowlist(self):
        mc = _make_model_config(base_url="https://prov.example/v1")

        def fake_urlopen(req, timeout=None):
            return FakeResp(
                b'{"data": [{"id": "prov/model-1"}, {"id": "other"}]}'
            )

        with mock.patch("scraper.api.model_config.urlopen", fake_urlopen):
            resp = self._req("post", "model_test", {
                "id": str(mc.pk), "kind": "models",
            })
        self.assertEqual(resp.status_code, 200)
        mc.refresh_from_db()
        self.assertTrue(mc.last_tests["models"]["ok"])

        # and a miss reads as a false, nameable result
        mc2 = _make_model_config(
            model_id="absent/model", base_url="https://prov.example/v1"
        )
        with mock.patch("scraper.api.model_config.urlopen", fake_urlopen):
            self._req("post", "model_test", {"id": str(mc2.pk), "kind": "models"})
        mc2.refresh_from_db()
        self.assertFalse(mc2.last_tests["models"]["ok"])
        self.assertIn("allowlist", mc2.last_tests["models"]["detail"])

    def test_model_test_failure_records_class_only(self):
        mc = _make_model_config(base_url="https://prov.example/v1")

        def boom(req, timeout=None):
            raise urllib.error.URLError("secret-host-unreachable")

        with mock.patch("scraper.api.model_config.urlopen", boom):
            resp = self._req("post", "model_test", {
                "id": str(mc.pk), "kind": "call",
            })
        self.assertEqual(resp.status_code, 200)
        mc.refresh_from_db()
        result = mc.last_tests["call"]
        self.assertFalse(result["ok"])
        self.assertEqual(result["detail"], "fetch failed: URLError")
        self.assertNotIn("secret-host", result["detail"])

    def test_model_test_unreadable_credential(self):
        cred = _make_credential(encrypted_key=b"tampered-token")
        mc = _make_model_config(
            base_url="https://prov.example/v1", credential=cred
        )
        with _env_key():
            resp = self._req("post", "model_test", {
                "id": str(mc.pk), "kind": "call",
            })
        self.assertEqual(resp.status_code, 200)
        mc.refresh_from_db()
        result = mc.last_tests["call"]
        self.assertFalse(result["ok"])
        self.assertIn("credential", result["detail"])


class TestFetchModels(TestCase):
    """LiteLLM-style add-model: pull the LIVE /models list from the row's
    own endpoint + credential (pre-save), so the admin picks instead of
    typing. Key material never appears in any response."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = _superuser()

    def _req(self, data, user=None):
        from scraper.api import model_config as api_mc

        url = reverse("intake_model_config_fetch_models")
        request = self.factory.post(url, data)
        request.user = user or self.user
        request.headers = {"x-requested-with": "XMLHttpRequest"}
        return api_mc.fetch_models(request)

    @staticmethod
    def _fake_models_response(ids):
        body = json.dumps({"data": [{"id": i} for i in ids]}).encode()

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return body

        return _Resp()

    def test_returns_live_model_ids(self):
        with mock.patch(
            "scraper.api.model_config.urlopen",
            return_value=self._fake_models_response(["m/b", "m/a"]),
        ) as up:
            with override_settings(LITELLM_BASE_URL=""):
                resp = self._req({"base_url": "https://p.example/v1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content)["models"], ["m/b", "m/a"])
        req = up.call_args.args[0]
        self.assertTrue(req.full_url.startswith("https://p.example/v1/models"))

    def test_credential_key_used_and_never_echoed(self):
        cred = _make_credential(name="zai")
        with _env_key():
            with mock.patch(
                "scraper.api.model_config.urlopen",
                return_value=self._fake_models_response(["m1"]),
            ) as up:
                resp = self._req(
                    {"base_url": "https://z.example/v4",
                     "credential": str(cred.pk)}
                )
        self.assertEqual(resp.status_code, 200)
        auth = up.call_args.args[0].headers["Authorization"]
        self.assertTrue(auth.startswith("Bearer "))
        self.assertNotIn("sk-test", resp.content.decode())

    def test_http_error_carries_status_code_only(self):
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(
                req.full_url, 401, "nope", {}, None
            )

        with mock.patch("scraper.api.model_config.urlopen", boom):
            resp = self._req({"base_url": "https://secret-host.example/v1"})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(json.loads(resp.content)["error"], "HTTP 401 fetching /models")
        self.assertNotIn("secret-host", resp.content.decode())

    def test_transport_error_carries_class_only(self):
        def boom(req, timeout=None):
            raise urllib.error.URLError("secret-host-unreachable")

        with mock.patch("scraper.api.model_config.urlopen", boom):
            resp = self._req({"base_url": "https://secret-host.example/v1"})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(json.loads(resp.content)["error"], "fetch failed: URLError")

    def test_blank_url_without_global_fallback_is_400(self):
        with override_settings(LITELLM_BASE_URL=""):
            resp = self._req({"base_url": ""})
        self.assertEqual(resp.status_code, 400)

    def test_global_key_fallback_when_no_credential(self):
        """No credential picked → the global LITELLM_API_KEY authenticates
        the fetch (same resolution as model_test), and the key value never
        reaches the response."""
        with override_settings(LITELLM_API_KEY="sk-global-fetch-key"):
            with mock.patch(
                "scraper.api.model_config.urlopen",
                return_value=self._fake_models_response(["m1"]),
            ) as up:
                resp = self._req({"base_url": "https://p.example/v1"})
        self.assertEqual(resp.status_code, 200)
        auth = up.call_args.args[0].headers["Authorization"]
        self.assertTrue(auth.startswith("Bearer "))
        self.assertNotIn("sk-global-fetch-key", resp.content.decode())

    def test_blank_form_url_is_400_even_when_global_env_set(self):
        # "There is no default url": the form's URL is the ONLY target — a
        # blank one is rejected even though LITELLM_BASE_URL is configured.
        with override_settings(LITELLM_BASE_URL="https://proxy.example/v1"):
            with mock.patch(
                "scraper.api.model_config.urlopen",
                return_value=self._fake_models_response(["m1"]),
            ) as up:
                resp = self._req({"base_url": ""})
        self.assertEqual(resp.status_code, 400)
        up.assert_not_called()

    def test_unknown_credential_is_404(self):
        resp = self._req({"base_url": "https://p.example/v1", "credential": "99999"})
        self.assertEqual(resp.status_code, 404)

    def test_unreadable_credential_names_class_only(self):
        cred = _make_credential(encrypted_key=b"tampered-token")
        with _env_key():
            resp = self._req(
                {"base_url": "https://p.example/v1", "credential": str(cred.pk)}
            )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("credential unreadable", json.loads(resp.content)["error"])


class TestModelConfigPage(TestCase):
    """The standalone /model-config/ page (panel removed from /intake)."""

    def setUp(self):
        self.factory = RequestFactory()

    def _get(self, user):
        from scraper.api import model_config as api_mc

        request = self.factory.get("/model-config/")
        request.user = user
        return api_mc.page(request)

    def test_anon_redirects_to_login(self):
        from django.contrib.auth.models import AnonymousUser

        resp = self._get(AnonymousUser())
        self.assertEqual(resp.status_code, 302)
        self.assertIn("login", resp["Location"])

    def test_non_superuser_forbidden(self):
        pleb = get_user_model().objects.create_user("pleb2", "p2@e.com", "pw")
        self.assertEqual(self._get(pleb).status_code, 403)

    def test_superuser_renders_tabs_and_action_urls(self):
        resp = self._get(_superuser())
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        for fragment in (
            'data-mc-tab="models"',
            'data-mc-tab="credentials"',
            'data-mc-tab="agents"',
            'id="mc-body"',
            'id="mc-fetch-models"',
            reverse("intake_model_config_model_save"),
            reverse("intake_model_config_fetch_models"),
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, body)

    def test_page_has_header_cta_summary_and_modal(self):
        """LiteLLM-style working: add/edit happen in a dialog opened from the
        page header CTA — not a permanent form strip under the table."""
        resp = self._get(_superuser())
        body = resp.content.decode()
        for fragment in (
            'id="mc-open-add"',       # header CTA
            'id="mc-summary"',        # models · active · routed line
            'id="mc-add-modal"',      # the dialog shell
            'id="mc-modal-model-form"',
            'id="mc-modal-cred-form"',
            'list="mc-endpoints"',
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, body)

    def test_sidebar_entry_gated_to_superuser(self):
        """Model Config is a first-class console section — sidebar item for
        admins, invisible to everyone else. The console sidebar lives in
        base.html (intake.html is self-contained and has none)."""
        from django.test import Client

        super_client = Client()
        super_client.force_login(_superuser())
        with self.subTest("superuser sees the sidebar entry"):
            body = super_client.get(reverse("home")).content.decode()
            self.assertIn('data-nav="model-config"', body)

        pleb = get_user_model().objects.create_user("pleb3", "p3@e.com", "pw")
        pleb_client = Client()
        pleb_client.force_login(pleb)
        with self.subTest("non-superuser does not"):
            body = pleb_client.get(reverse("home")).content.decode()
            self.assertNotIn('data-nav="model-config"', body)


class TestProviderAndStatusColumns(TestCase):
    """LiteLLM-style table: provider + status derived for display (no new
    stored fields — provider comes from the credential, else the row's own
    URL host; there is no third 'global proxy' branch)."""

    def test_provider_from_credential_then_host(self):
        from scraper.api import model_config as api_mc

        cred = _make_credential(name="zai main", provider="zai")
        _make_model_config(name="via cred", credential=cred)
        _make_model_config(
            name="via host", base_url="https://proxy.example/v1"
        )
        ctx = api_mc._panel_context()
        providers = {m["name"]: m["provider"] for m in ctx["mc_models"]}
        self.assertEqual(providers["via cred"], "zai")
        self.assertEqual(providers["via host"], "proxy.example")

    def test_status_from_last_tests(self):
        from scraper.api import model_config as api_mc

        _make_model_config(
            name="healthy", last_tests={"call": {"ok": True}}
        )
        _make_model_config(
            name="failing", last_tests={"call": {"ok": False}}
        )
        _make_model_config(name="untested", last_tests={})
        ctx = api_mc._panel_context()
        status = {m["name"]: m["status"] for m in ctx["mc_models"]}
        self.assertEqual(status["healthy"], "healthy")
        self.assertEqual(status["failing"], "failing")
        self.assertEqual(status["untested"], "untested")

    def test_panel_html_carries_status_badges(self):
        _make_model_config(name="healthy row", last_tests={"call": {"ok": True}})
        body = self._panel_html()
        self.assertIn("healthy row", body)
        self.assertIn("mc-status-healthy", body)

    @staticmethod
    def _panel_html():
        from django.test import RequestFactory
        from scraper.api import model_config as api_mc

        request = RequestFactory().get("/intake/model-config/")
        request.user = _superuser()
        request.headers = {"x-requested-with": "XMLHttpRequest"}
        return api_mc.panel(request).content.decode()
