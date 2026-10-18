"""[wave-68 D6.2] stream_usage: usage chunks on every streamed lane.

langchain-openai (1.6.2, wheel-verified) auto-requests
``stream_options={"include_usage": True}`` ONLY when no custom base_url is
set (chat_models/base.py:889-909). ``get_llm`` ALWAYS sets
``openai_api_base``, so without an explicit ``stream_usage=True`` no
streamed call carries ``usage_metadata`` — and the lanes this wave's A/B
telemetry measures are exactly the streamed ones (all litellm lanes are
force-streamed, llm.py:833-835; the writer lane streams since wave-58).
The result would be asymmetric telemetry: non-streamed Z.AI analysis
calls report tokens while every experiment arm reports none.

Assertions are on the BUILT client object (guardian: behavior, not
source-string pins). ``LLM_STREAM_USAGE=0`` is the parachute for a
provider that 400s on ``stream_options`` — a 400 there kills every
streaming call, so it must be escapable without a code change.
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

from agents.llm import get_llm  # noqa: E402
from django.conf import settings  # noqa: E402


class TestStreamUsage:
    def test_forced_streaming_lane_sets_stream_usage(self):
        client = get_llm(model="glm-5-turbo", streaming=True)
        assert client.streaming is True
        assert client.stream_usage is True, (
            "a forced-streaming lane must request usage chunks, or its "
            "AIMessage carries no usage_metadata and the [MODEL] row "
            "reports tokens=na"
        )

    def test_litellm_default_streaming_lane_sets_stream_usage(self):
        # litellm-routed models force streaming (llm.py:833-835) — the lane
        # the whole A/B rides. Routing is armed via patched settings; no
        # network happens at client construction.
        with mock.patch.object(settings, "LITELLM_ENABLED", True), \
                mock.patch.object(settings, "LITELLM_API_KEY", "test-key"):
            client = get_llm(
                model="litellm/openrouter/deepseek/deepseek-v4.1-flash"
            )
        assert client.streaming is True
        assert client.stream_usage is True

    def test_non_streaming_lane_leaves_stream_usage_unset(self):
        client = get_llm(model="glm-5-turbo")
        assert client.streaming is False
        assert getattr(client, "stream_usage", None) is not True, (
            "non-streamed behavior must stay byte-identical"
        )

    def test_llm_stream_usage_parachute_disables_it(self):
        with mock.patch.object(settings, "LLM_STREAM_USAGE", False):
            client = get_llm(model="glm-5-turbo", streaming=True)
        assert client.streaming is True
        assert getattr(client, "stream_usage", None) is not True, (
            "LLM_STREAM_USAGE=0 must be a no-code-change escape hatch for "
            "a provider that rejects stream_options"
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
