"""[wave-68 D1/D5] AgentModelConfig: registry, model, seed migration 0052.

One row per configurable LLM consumer: the 8 react-agent prompt stems plus
``field-map`` and ``utility-small`` (the get_small_llm consumers, split out
because the field-map leg has a designed 20s one-shot latency contract the
react agents don't share). Blank model = follow env; ``enabled`` default
False (resolution follows env). The registry is a LITERAL frozenset in
scraper/models.py — no module-level import of agents.* (import-safety runs
both directions today: subagents imports scraper.models at function level
only, and models.py must keep importing agents at function level only).
Django admin LogEntry covers the audit trail; no custom event table.
"""

import ast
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
from django.core.exceptions import ValidationError  # noqa: E402

from scraper.models import AgentModelConfig, AGENT_MODEL_REGISTRY  # noqa: E402

UTILITY_KEYS = {"field-map", "utility-small"}


def _agent_prompt_stems():
    # function-level import (precedent: test_playground_agent_choices.py) —
    # keeps this module importable before django app registry is loaded.
    from agents.subagents import AGENT_PROMPT_MAP

    return set(AGENT_PROMPT_MAP.values())


class TestRegistry:
    def test_registry_covers_every_react_agent_stem(self):
        stems = _agent_prompt_stems()
        assert stems <= AGENT_MODEL_REGISTRY, (
            f"registry missing react stems: {sorted(stems - AGENT_MODEL_REGISTRY)}"
        )

    def test_registry_has_exactly_the_two_utility_keys(self):
        assert UTILITY_KEYS <= AGENT_MODEL_REGISTRY
        extra = AGENT_MODEL_REGISTRY - _agent_prompt_stems() - UTILITY_KEYS
        assert extra == set(), (
            f"registry keys beyond react stems + utility pair: {sorted(extra)}"
        )

    def test_non_llm_agent_names_are_not_configurable(self):
        # browser-traverse / scraper-analyzer are not LLM react agents —
        # they were the playground KeyError class (wave-68-bonus).
        assert "browser-traverse" not in AGENT_MODEL_REGISTRY
        assert "scraper-analyzer" not in AGENT_MODEL_REGISTRY

    def test_models_module_has_no_module_level_agents_import(self):
        # source contract: scraper/models.py must not import agents.* at
        # module level (Django loads models before the agent graph modules
        # are safe to import; both sides already rely on function-level
        # imports — this pins it).
        src_path = os.path.join(ROOT, "webapp", "scraper", "models.py")
        tree = ast.parse(open(src_path, encoding="utf-8").read())
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(
                    node, ast.Import
                ) else [node.module or ""]
                assert not any(n == "agents" or n.startswith("agents.") for n in names), (
                    f"module-level agents import at line {node.lineno}"
                )


@pytest.mark.django_db
class TestModel:
    def test_model_fields(self):
        f = AgentModelConfig._meta.get_field
        assert f("agent").unique
        assert f("model").blank
        assert f("enabled").default is False

    def test_callable_choices_reject_unknown_agent(self):
        field = AgentModelConfig._meta.get_field("agent")
        choices = field.choices() if callable(field.choices) else field.choices
        valid = {c[0] for c in choices}
        assert valid == AGENT_MODEL_REGISTRY
        assert "browser-traverse" not in valid

    def test_clean_rejects_whitespace_in_model(self):
        row = AgentModelConfig(agent="cleanup", model="glm 5 flash", enabled=True)
        with pytest.raises(ValidationError, match="whitespace"):
            row.clean()

    def test_clean_accepts_prefixed_model(self):
        row = AgentModelConfig(
            agent="cleanup",
            model="litellm/openrouter/deepseek/deepseek-v4.1-flash",
            enabled=True,
        )
        row.clean()  # must not raise


@pytest.mark.django_db
class TestResolution:
    """resolve_agent_model: DB read at build time, never raises, explicitly
    behavior-preserving. Env values are NOT litellm-guarded (only DB rows
    are — a litellm-prefixed env CODE_WRITER_MODEL with routing off still
    raises at get_llm, exactly as today)."""

    @staticmethod
    def _resolve(key, **setting_overrides):
        from unittest import mock as _m

        from django.conf import settings as dj_settings

        from agents.llm import resolve_agent_model

        with _m.patch.object(dj_settings, "AGENT_MODEL_CONFIG_ENABLED", True):
            patches = [
                _m.patch.object(dj_settings, k, v) for k, v in setting_overrides.items()
            ]
            for p in patches:
                p.start()
            try:
                return resolve_agent_model(key)
            finally:
                for p in patches:
                    p.stop()

    def test_enabled_row_wins(self):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="litellm/openrouter/z-ai/glm-5.3-flash", enabled=True
        )
        assert self._resolve(
            "cleanup", ZAI_MAIN_MODEL="env-main"
        ) == ("litellm/openrouter/z-ai/glm-5.3-flash", "admin")

    def test_disabled_row_follows_env(self):
        AgentModelConfig.objects.filter(agent="cleanup").update(model="something", enabled=False)
        assert self._resolve("cleanup", ZAI_MAIN_MODEL="env-main") == ("env-main", "env")

    def test_enabled_row_with_blank_model_follows_env(self):
        AgentModelConfig.objects.filter(agent="cleanup").update(model="   ", enabled=True)
        assert self._resolve("cleanup", ZAI_MAIN_MODEL="env-main") == ("env-main", "env")

    def test_missing_row_follows_env(self):
        assert self._resolve("site-analyzer", ZAI_MAIN_MODEL="env-main") == ("env-main", "env")

    def test_db_error_follows_env_with_warning(self, caplog):
        from unittest import mock

        def boom(*a, **kw):
            raise RuntimeError("db down")

        with mock.patch.object(AgentModelConfig.objects, "filter", side_effect=boom):
            with caplog.at_level("WARNING", logger="agents.llm"):
                assert self._resolve("cleanup", ZAI_MAIN_MODEL="env-main") == ("env-main", "env")
        assert any("MODEL-CONFIG" in r.message for r in caplog.records)

    def test_litellm_row_with_routing_off_follows_env_with_warning(self, caplog):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="litellm/openrouter/z-ai/glm-5.3-flash", enabled=True
        )
        with caplog.at_level("WARNING", logger="agents.llm"):
            assert self._resolve(
                "cleanup", LITELLM_ENABLED=False, ZAI_MAIN_MODEL="env-main"
            ) == ("env-main", "env")
        assert any("MODEL-CONFIG" in r.message for r in caplog.records)

    def test_litellm_row_with_routing_on_is_admin(self):
        AgentModelConfig.objects.filter(agent="cleanup").update(
            model="litellm/openrouter/z-ai/glm-5.3-flash", enabled=True
        )
        assert self._resolve(
            "cleanup", LITELLM_ENABLED=True, LITELLM_API_KEY="k", ZAI_MAIN_MODEL="env-main"
        ) == ("litellm/openrouter/z-ai/glm-5.3-flash", "admin")

    def test_plain_row_needs_no_routing(self):
        AgentModelConfig.objects.filter(agent="cleanup").update(model="glm-5.3-flash", enabled=True)
        assert self._resolve("cleanup") == ("glm-5.3-flash", "admin")

    def test_kill_switch_forces_env(self):
        from unittest import mock

        from django.conf import settings as dj_settings

        from agents.llm import resolve_agent_model

        AgentModelConfig.objects.filter(agent="cleanup").update(model="admin-model", enabled=True)
        with mock.patch.object(dj_settings, "AGENT_MODEL_CONFIG_ENABLED", False), \
                mock.patch.object(dj_settings, "ZAI_MAIN_MODEL", "env-main"):
            assert resolve_agent_model("cleanup") == ("env-main", "env")

    def test_env_key_mapping(self):
        AgentModelConfig.objects.all().delete()
        assert self._resolve(
            "code-writer", CODE_WRITER_MODEL="writer-env"
        ) == ("writer-env", "env")
        assert self._resolve(
            "field-map", ZAI_SMALL_MODEL="small-env"
        ) == ("small-env", "env")
        assert self._resolve(
            "utility-small", ZAI_SMALL_MODEL="small-env"
        ) == ("small-env", "env")
        assert self._resolve(
            "code-tester", ZAI_MAIN_MODEL="main-env"
        ) == ("main-env", "env")

    def test_empty_env_coerces_to_hard_default(self):
        assert self._resolve("site-analyzer", ZAI_MAIN_MODEL="") == ("glm-5-turbo", "env")


@pytest.mark.django_db
class TestSeedMigration:
    def test_all_ten_rows_seeded_disabled_blank(self):
        rows = AgentModelConfig.objects.all()
        assert set(rows.values_list("agent", flat=True)) == AGENT_MODEL_REGISTRY
        for row in rows:
            assert row.enabled is False
            assert row.model == ""

    def test_reseed_is_idempotent(self):
        # the seed migration is a get_or_create loop — re-running it (the
        # exact body) must neither duplicate rows nor clobber edits.
        before = {
            r.agent: (r.model, r.enabled)
            for r in AgentModelConfig.objects.all()
        }
        for key in AGENT_MODEL_REGISTRY:
            AgentModelConfig.objects.get_or_create(
                agent=key, defaults={"model": "", "enabled": False}
            )
        after = {
            r.agent: (r.model, r.enabled)
            for r in AgentModelConfig.objects.all()
        }
        assert len(after) == len(before) == len(AGENT_MODEL_REGISTRY)
        assert before == after


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
