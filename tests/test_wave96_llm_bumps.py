"""Wave-96 P1 pins: the LLM-stack bumps must not silently change runtime behavior.

P1 scope (wave-96 upgrade program): django 5.2.20 security + langchain-openai
1.8.10 + FORCED langchain-core 1.9.5 + litellm 1.113.5 + headroom-ai 0.46.0
(dead dep, kept per spec). langchain-openai's ``stream_chunk_timeout`` field
(already present in 1.8.5 — provenance: field + 120s default read from the
INSTALLED 1.8.5 chat_models/base.py:1142; identical in the 1.8.10 wheel) is
ASYNC-ONLY (actuation at base.py:1859/:2282, both ``_astream`` paths), fires
on genuine CONTENT silence (SSE keepalives do not reset it), defaults to
120s, and is TIGHTER than this app's own no-chunk guard
(``LLM_NO_CHUNK_TIMEOUT`` 240s global / 300s writer-lane override via
``_no_chunk_timeout_override``) whose writer-lane measured first-chunk p95 is
141.3s — above 120s. Today it is dormant: the worker graph streams SYNC and
the watchdog actuates on async paths only. These tests pin the invariant:
every ChatOpenAI this app builds carries ``stream_chunk_timeout=None``, so
the library-internal watchdog can never silently become the owner of chunk
timing (e.g. if a future lane goes async) — the app's own watchdog
(``_consume_with_no_chunk_deadline``) stays the single owner. Setting None is
behavior-preserving on every path in use today (sync streaming is unaffected
by the field either way); re-enabling the library watchdog later must be an
explicit, measured change (never silent).
"""

from __future__ import annotations

import unittest.mock as mock


class _FakeSettings:
    """Minimal settings object for the lazy getattr reads in llm.py."""

    def __init__(self, **overrides):
        self.ZAI_BASE_URL = "https://zai.example/v4"
        self.ZAI_API_KEY = "zai-key"
        self.ZAI_MAIN_MODEL = "glm-5-turbo"
        self.ZAI_SMALL_MODEL = "glm-5-turbo"
        self.ZAI_FALLBACK_MODEL = "glm-5-turbo"
        self.LITELLM_ENABLED = True
        self.LITELLM_BASE_URL = "https://litellm.example/v1"
        self.LITELLM_API_KEY = "litellm-key"
        self.LITELLM_MODEL_PREFIXES = "litellm/"
        self.LITELLM_FALLBACK_MODEL = ""
        self.LLM_CLASSIFIED_RETRY = True
        self.LLM_REQUEST_TIMEOUT = 300
        self.LLM_MAX_RETRIES = 5
        for k, v in overrides.items():
            setattr(self, k, v)


def _built(model: str):
    """Build through get_llm — the exact path the fix lands in (base_kwargs)."""
    import agents.llm as llm

    with mock.patch.object(llm, "settings", _FakeSettings()), mock.patch.object(
        llm, "effective_model", side_effect=lambda p, fallback=None: p
    ):
        return llm.get_llm(model=model)


class TestStreamChunkTimeoutDefeated:
    """langchain-openai 1.8.10's new 120s default must not reach our lanes."""

    def test_zai_lane_stream_chunk_timeout_is_none(self):
        model = _built("glm-5.2")
        assert getattr(model, "stream_chunk_timeout", "MISSING") is None

    def test_litellm_writer_lane_stream_chunk_timeout_is_none(self):
        """The streaming litellm lane is the async path the 120s default hits."""
        model = _built("litellm/standardcompute")
        assert getattr(model, "stream_chunk_timeout", "MISSING") is None
        assert model.streaming is True
