"""[wave-68 D2] _build_agent wiring: behavior-preserving model resolution.

The wave's FIRST red test (guardian): resolution replaces the CODE_WRITER_MODEL
override read at subagents.py:1444-1447, and the naive substitution would
silently ship the stretched ladder to all 8 stems — ``_AGENT_RETRY_OVERRIDES``
is populated for EVERY stem (subagents.py:188) and resolution returns a truthy
model for every stem. The pinned contract:

- code-writer → get_llm branch ALWAYS (today's override branch: stretched
  ladder + per-agent timeout + streaming), whatever the source.
- admin-overridden agent → get_llm branch with retry_cfg=None and the default
  timeout (identical to the main-branch client it replaces).
- every env-model agent → get_main_llm branch, byte-identical to today.

Every assertion is on the BUILT objects (client + agent attributes), not
source strings.
"""

import os
import sys
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "webapp")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.environ.setdefault("CODE_WRITER_EMBED_MODE", "off")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from agents import subagents as sub  # noqa: E402
from agents.llm import _effective_retry_cfg, get_llm  # noqa: E402
from django.conf import settings  # noqa: E402
from scraper.models import AgentModelConfig  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_wave58_writer_streaming import _client_of  # noqa: E402


def _global_timeout():
    return getattr(settings, "LLM_REQUEST_TIMEOUT", 600)


class TestBehaviorPreservation:
    @pytest.mark.django_db
    def test_env_non_writer_keeps_main_branch(self):
        AgentModelConfig.objects.filter(agent="cleanup").update(model="", enabled=False)
        agent = sub.create_cleanup_agent(site_slug="wiringt")
        client = _client_of(agent)
        assert getattr(client, "_retry_cfg_override", None) is None, (
            "an env-model non-writer must stay on the fast global ladder"
        )
        assert _effective_retry_cfg(client)["transient_max"] == 2, (
            "global default ladder: transient_max=2 (llm.py LLM_RETRY_TRANSIENT_MAX)"
        )
        assert client.request_timeout == _global_timeout()
        assert client.streaming is False, (
            "Z.AI-routed analysis agents keep the non-streaming default"
        )

    @pytest.mark.django_db
    def test_admin_non_writer_gets_default_ladder_not_stretched(self):
        # THE regression pin (critic-1 B1): an admin flip moves the agent to
        # the get_llm branch, and .get() would hand back the STRETCHED dict —
        # it must be gated to code-writer only.
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="glm-5.3-flash", enabled=True
        )
        agent = sub.create_cleanup_agent(site_slug="wiringt")
        client = _client_of(agent)
        assert getattr(client, "_retry_cfg_override", None) is None, (
            "admin-overridden non-writer must NOT inherit the stretched ladder"
        )
        assert _effective_retry_cfg(client)["transient_max"] == 2
        assert client.request_timeout == _global_timeout(), (
            "non-writer stems get no per-agent timeout (behavior-preserving)"
        )
        assert client.model == "glm-5.3-flash"

    @pytest.mark.django_db
    def test_writer_keeps_stretched_ladder_and_timeout(self):
        agent = sub.create_code_writer(
            site_slug="wiringt", template_code="x = 1\n", embed_mode="off",
            embed_kind="file",
        )
        client = _client_of(agent)
        override = getattr(client, "_retry_cfg_override", None)
        assert override is not None and override.get("transient_max") == 4, (
            "code-writer keeps the stretched ladder whatever the source"
        )
        assert client.request_timeout == sub._agent_llm_timeouts().get("code-writer"), (
            "code-writer keeps its per-agent timeout (env-driven, e.g. "
            "CODE_WRITER_LLM_TIMEOUT) — pin the map value, not a magic number"
        )

    @pytest.mark.django_db
    def test_agent_identity_stamped_with_requested_effective_source(self):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="glm-5.3-flash", enabled=True
        )
        agent = sub.create_cleanup_agent(site_slug="wiringt")
        ident = getattr(agent, "_model_identity", None)
        assert ident == {
            "requested": "glm-5.3-flash",
            "effective": "glm-5.3-flash",
            "source": "admin",
            "ladder": "default",
        }, "the [MODEL] row's source of truth on success AND dead paths"

    @pytest.mark.django_db
    def test_writer_identity_ladder_is_stretched(self):
        agent = sub.create_code_writer(
            site_slug="wiringt", template_code="x = 1\n", embed_mode="off",
            embed_kind="file",
        )
        assert getattr(agent, "_model_identity", None)["ladder"] == "stretched"

    @pytest.mark.django_db
    def test_env_agent_identity_source_is_env(self):
        AgentModelConfig.objects.filter(agent="cleanup").update(model="", enabled=False)
        agent = sub.create_cleanup_agent(site_slug="wiringt")
        ident = getattr(agent, "_model_identity", None)
        assert ident["source"] == "env"
        assert ident["requested"] == getattr(settings, "ZAI_MAIN_MODEL", "glm-5-turbo")

    @pytest.mark.django_db
    def test_build_log_carries_model_and_source(self, caplog):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="glm-5.3-flash", enabled=True
        )
        with caplog.at_level("INFO", logger="agents.subagents"):
            sub.create_cleanup_agent(site_slug="wiringt")
        line = next(r for r in caplog.records if "Creating agent 'cleanup'" in r.message)
        assert "model=glm-5.3-flash" in line.message
        assert "source=admin" in line.message


class TestSmallLLMWiring:
    """[wave-68 D2] get_small_llm resolves utility-small; the field-map
    adapter gets its own key (designed 20s one-shot — a slow proxy model
    there silently degrades field mapping). Key split: a field-map flip
    must NOT move url-judge/probe/discovery/traversal."""

    @pytest.mark.django_db
    def test_get_small_llm_uses_utility_small_row(self):
        from agents.llm import get_small_llm

        AgentModelConfig.objects.filter(agent="utility-small").update(
            model="glm-5.3-flash", enabled=True
        )
        assert get_small_llm().model == "glm-5.3-flash"

    @pytest.mark.django_db
    def test_field_map_llm_uses_field_map_row_and_20s(self):
        from agents.llm import get_field_map_llm

        AgentModelConfig.objects.filter(agent="field-map").update(
            model="litellm/openrouter/deepseek/deepseek-v4.1-flash", enabled=True
        )
        client = get_field_map_llm()
        assert client.model == "openrouter/deepseek/deepseek-v4.1-flash"  # stripped
        assert client.request_timeout == 20

    @pytest.mark.django_db
    def test_field_map_flip_does_not_leak_to_utility(self):
        from agents.llm import get_small_llm

        AgentModelConfig.objects.filter(agent="field-map").update(
            model="glm-5.3-flash", enabled=True
        )
        AgentModelConfig.objects.filter(agent="utility-small").update(
            model="", enabled=False
        )
        with mock.patch.object(settings, "ZAI_SMALL_MODEL", "env-small"):
            # env small-model must surface, NOT the field-map row's model
            assert get_small_llm().model == "env-small"


class TestInvokeIdentityInjection:
    """[wave-68 D6.1] _invoke_agent_with_timeout (and its async twin) copy the
    build-time identity onto EVERY result shape — success, exception box,
    wall-clock death, budget refusal — so _persist_agent_logs can emit the
    [MODEL] row from ONE seam without touching its 12 call sites."""

    @staticmethod
    def _agent():
        class _FakeAgent:
            _model_identity = {
                "requested": "glm-5.3-flash", "effective": "glm-5.3-flash",
                "source": "admin",
            }

        return _FakeAgent()

    def _run(self, agent, timeout=5.0, agent_cfg=None, monkeypatch=None):
        import agents.graph as g

        monkeypatch.setattr(g, "_async_execution_enabled", lambda phase: False)
        return g._invoke_agent_with_timeout(
            agent, [], agent_cfg or {}, "cleanup", None,
            timeout=timeout, allow_activity_extension=False,
        )

    def test_success_result_carries_identity(self, monkeypatch):

        class _A(self._agent().__class__):
            def invoke(self, messages, cfg):
                return {"messages": ["ai"]}

        agent = _A()
        import agents.graph as g

        monkeypatch.setattr(g, "_async_execution_enabled", lambda phase: False)
        result = g._invoke_agent_with_timeout(
            agent, [], {}, "cleanup", None, timeout=5.0,
            allow_activity_extension=False,
        )
        assert result.get("_model_identity") == agent._model_identity

    def test_exception_box_carries_identity(self, monkeypatch):
        class _A(self._agent().__class__):
            def invoke(self, messages, cfg):
                raise ValueError("boom")

        result = self._run(_A(), monkeypatch=monkeypatch)
        assert result.get("_error_class") == "ValueError"
        assert result.get("_model_identity")["requested"] == "glm-5.3-flash"

    def test_budget_refusal_carries_identity(self, monkeypatch):
        import time as _t

        cfg = {"configurable": {"task_deadline": _t.time() - 10_000}}
        result = self._run(self._agent(), timeout=900.0, agent_cfg=cfg,
                           monkeypatch=monkeypatch)
        assert result.get("_error_class") == "BudgetRefused"
        assert result.get("_model_identity")["source"] == "admin"

    def test_wall_clock_death_carries_identity(self, monkeypatch):
        import time as _t

        class _A(self._agent().__class__):
            def invoke(self, messages, cfg):
                _t.sleep(5)

        result = self._run(_A(), timeout=0.2, monkeypatch=monkeypatch)
        assert result.get("_error_class") == "WallClockTimeout"
        assert result.get("_model_identity")["requested"] == "glm-5.3-flash"

    def test_async_wall_clock_death_carries_identity(self, monkeypatch):
        import asyncio

        import agents.graph as g

        class _A(self._agent().__class__):
            async def ainvoke(self, messages, cfg):
                await asyncio.sleep(5)

        monkeypatch.setattr(g, "_async_execution_enabled", lambda phase: True)
        result = g._invoke_agent_with_timeout(
            _A(), [], {}, "cleanup", None, timeout=0.2,
            allow_activity_extension=False,
        )
        assert result.get("_error_class") == "WallClockTimeout"
        assert result.get("_model_identity")["requested"] == "glm-5.3-flash"

    def test_agent_without_identity_stays_clean(self, monkeypatch):
        class _Bare:
            def invoke(self, messages, cfg):
                return {"messages": ["ai"]}

        import agents.graph as g

        monkeypatch.setattr(g, "_async_execution_enabled", lambda phase: False)
        result = g._invoke_agent_with_timeout(
            _Bare(), [], {}, "cleanup", None, timeout=5.0,
            allow_activity_extension=False,
        )
        assert "_model_identity" not in result


class TestGetLLMIdentityStamp:
    def test_client_stamps_requested_and_effective(self):
        with mock.patch.object(settings, "LITELLM_ENABLED", True), \
                mock.patch.object(settings, "LITELLM_API_KEY", "test-key"):
            client = get_llm(model="litellm/openrouter/z-ai/glm-5.3-flash")
        ident = getattr(client, "_model_identity", None)
        # effective = the POST-BREAKER-SWAP model (identical when untripped);
        # the litellm/ prefix strip is a _provider_for detail, not identity.
        assert ident["requested"] == "litellm/openrouter/z-ai/glm-5.3-flash"
        assert ident["effective"] == ident["requested"]

    def test_plain_client_identity(self):
        client = get_llm(model="glm-5.3-flash")
        assert getattr(client, "_model_identity", None) == {
            "requested": "glm-5.3-flash",
            "effective": "glm-5.3-flash",
        }


class TestWriterGateProviderSkip:
    """[wave-68 D7] The window gate's canary hard-hits Z.AI (ZAI_BASE_URL,
    ZAI_API_KEY, Z.AI window semantics). A writer whose EFFECTIVE model
    routes elsewhere — the LiteLLM proxy, any non-Z.AI base — must skip the
    gate: waiting out a Z.AI window would stall a proxy-routed job up to
    WRITER_WINDOW_GATE_SLEEP × cycles for a window it will never hit.
    Unknown identity (pre-wave-68 agent shapes) → gate applies: fail toward
    the status quo, never toward skipping a real protection."""

    @staticmethod
    def _agent_with_effective(effective):
        class _A:
            _model_identity = {"requested": "m", "effective": effective}

        return _A()

    def test_litellm_routed_writer_skips_gate(self, monkeypatch):
        from agents import graph as g

        monkeypatch.setattr(settings, "LITELLM_ENABLED", True)
        monkeypatch.setattr(settings, "LITELLM_API_KEY", "k")
        monkeypatch.setattr(
            settings, "LITELLM_BASE_URL", "https://proxy.example/v1"
        )
        skip, why = g._writer_gate_skipped_for(
            self._agent_with_effective(
                "litellm/openrouter/z-ai/glm-5.3-flash"
            )
        )
        assert skip is True
        assert "litellm/" in why

    def test_zai_routed_writer_keeps_gate(self, monkeypatch):
        from agents import graph as g

        monkeypatch.setattr(settings, "LITELLM_ENABLED", True)
        monkeypatch.setattr(settings, "LITELLM_API_KEY", "k")
        monkeypatch.setattr(
            settings, "ZAI_BASE_URL", "https://api.z.ai/api/coding/paas/v4/"
        )
        skip, why = g._writer_gate_skipped_for(
            self._agent_with_effective("glm-5.3-flash")
        )
        assert skip is False
        assert why == ""

    def test_litellm_prefix_with_routing_off_keeps_gate(self, monkeypatch):
        # Routing off in the worker means a litellm/ name would DEGRADE to
        # Z.AI at request time (_provider_for) — the Z.AI canary applies.
        from agents import graph as g

        monkeypatch.setattr(settings, "LITELLM_ENABLED", False)
        skip, _ = g._writer_gate_skipped_for(
            self._agent_with_effective(
                "litellm/openrouter/z-ai/glm-5.3-flash"
            )
        )
        assert skip is False

    def test_unknown_identity_keeps_gate(self):
        from agents import graph as g

        class _Bare:
            pass

        skip, _ = g._writer_gate_skipped_for(_Bare())
        assert skip is False

    def test_gate_never_fires_canary_when_skipped(self, monkeypatch):
        from agents import graph as g

        monkeypatch.setattr(settings, "LITELLM_ENABLED", True)
        monkeypatch.setattr(settings, "LITELLM_API_KEY", "k")
        monkeypatch.setattr(
            settings, "LITELLM_BASE_URL", "https://proxy.example/v1"
        )

        def _explode():
            raise AssertionError("canary must not fire for a skipped gate")

        monkeypatch.setattr(g, "_writer_canary_payload", _explode)
        assert (
            g._writer_window_gate(
                1, agent=self._agent_with_effective(
                    "litellm/openrouter/deepseek/deepseek-v4.1-flash"
                )
            )
            is True
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
