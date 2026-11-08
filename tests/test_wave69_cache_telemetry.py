"""[wave-69 P0] Per-call cache telemetry — the measurement that makes the
prefix-stability fix provable.

Two altitudes, both fail-open (telemetry must never break a call):
1. ``[LLM-CACHE]`` stdout line per SUCCESSFUL LLM call, emitted from
   ClassifiedRetryChatOpenAI._stream/_astream/_generate (the single funnel:
   every litellm lane forces streaming=True, so invoke() routes through
   _stream). Fields: job, agent, model, duration, input/output tokens,
   cache_read tokens (LiteLLM's normalization of DeepSeek
   prompt_cache_hit_tokens — langchain-openai maps it to
   usage_metadata.input_token_details.cache_read), hit ratio, provider tag.
   Known blind spot (documented): failed retry attempts report no usage, so
   aborted-prefill spend is bounded via the LiteLLM-spend/OpenRouter-activity
   reconciliation instead, not this line.
2. ``[MODEL]`` SessionLog row gains ``tokens_cache_read`` (additive; the
   whitespace parser takes defaults, so legacy rows read "na" — NO migration).

Kill-switch: LLM_CACHE_TELEMETRY=0 silences altitude 1 (and the row token
stays additive — the emitter is behind the same flag only for the line; the
row always sums what usage carries).
"""

import logging
import os
import sys
import time
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "webapp")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from django.test import override_settings  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402

import agents.graph as g  # noqa: E402
import agents.llm as llm_mod  # noqa: E402
from agents.tools.context import clear_tool_context, set_tool_context  # noqa: E402
from scraper.models import ScrapeJob, SessionLog  # noqa: E402

USAGE = {
    "input_tokens": 10_000,
    "output_tokens": 500,
    "total_tokens": 10_500,
    "input_token_details": {"cache_read": 8_000},
}


class _Chunk(SimpleNamespace):
    """Minimal stream chunk: usage_metadata + optional response_metadata."""


def _chunk(usage=None, meta=None):
    kw = {}
    if usage is not None:
        kw["usage_metadata"] = usage
    if meta is not None:
        kw["response_metadata"] = meta
    return _Chunk(**kw)


def _client():
    c = llm_mod.ClassifiedRetryChatOpenAI(
        max_retries=0,
        model="deepseek/deepseek-v4.1-flash-1017",
        openai_api_key="test-key",
        openai_api_base="http://127.0.0.1:9/v1",
    )
    c._breaker_name = "litellm/openrouter/deepseek/deepseek-v4.1-flash-1017"
    return c


@pytest.fixture(autouse=True)
def _clean_ctx():
    yield
    clear_tool_context()


# ---------------------------------------------------------------------------
# Altitude 1 helpers
# ---------------------------------------------------------------------------


class TestUsageFromChunks:
    def test_final_chunk_usage_wins(self):
        chunks = [_chunk(), _chunk(usage={"input_tokens": 1, "output_tokens": 1}),
                  _chunk(usage=USAGE)]
        u = llm_mod._usage_from_chunks(chunks)
        assert u["in"] == 10_000
        assert u["out"] == 500
        assert u["cache_read"] == 8_000

    def test_no_usage_anywhere_empty(self):
        assert llm_mod._usage_from_chunks([_chunk(), _chunk()]) == {}

    def test_garbage_input_empty(self):
        assert llm_mod._usage_from_chunks([]) == {}
        assert llm_mod._usage_from_chunks([object(), "x", None]) == {}

    def test_generation_chunk_wrapper_usage_found(self):
        """[wave-69 P0b] The internal ``_stream``/``_astream`` generators yield
        ``ChatGenerationChunk`` WRAPPERS — usage_metadata rides on
        ``.message``, not on the chunk itself. The public ``.stream()`` API
        unwraps to AIMessageChunk (what the older fakes mirrored), which is
        why this class went undetected: live-probed, the writer's buffered
        chunks carry usage ONLY at ``.message`` level and ``_provider_tag``
        must dig there too (else provider=na forever)."""
        from langchain_core.messages import AIMessageChunk
        from langchain_core.outputs import ChatGenerationChunk

        plain = ChatGenerationChunk(message=AIMessageChunk(content="OK"))
        with_usage = ChatGenerationChunk(
            message=AIMessageChunk(
                content="",
                usage_metadata={
                    "input_tokens": 10_000,
                    "output_tokens": 500,
                    "total_tokens": 10_500,
                    "input_token_details": {"cache_read": 8_000},
                },
                response_metadata={"model_provider": "openai"},
            )
        )
        u = llm_mod._usage_from_chunks([plain, with_usage])
        assert u["in"] == 10_000
        assert u["out"] == 500
        assert u["cache_read"] == 8_000
        assert u["provider"] == "openai"


# ---------------------------------------------------------------------------
# Altitude 1: the [LLM-CACHE] line
# ---------------------------------------------------------------------------


def _patch_parent(method_name, replacement):
    """Patch the FIRST class after ClassifiedRetryChatOpenAI in the MRO that
    owns ``method_name`` — precisely where the override's ``super()`` call
    resolves. Stubbing the override ITSELF would bypass the telemetry under
    test; stubbing the parent keeps the real override in play (the same depth
    the _stream lane already uses via _consume_with_no_chunk_deadline)."""
    for klass in llm_mod.ClassifiedRetryChatOpenAI.__mro__[1:]:
        if method_name in klass.__dict__:
            orig = klass.__dict__[method_name]
            setattr(klass, method_name, replacement)
            return klass, orig
    raise AssertionError(f"no parent class defines {method_name}")


@pytest.mark.parametrize("lane", ["_stream", "_astream", "_generate"])
def test_one_cache_line_per_successful_call(lane, caplog):
    c = _client()
    chunks = [_chunk(), _chunk(usage=USAGE)]
    restore = None

    if lane == "_stream":
        orig = llm_mod._consume_with_no_chunk_deadline

        def _fake_consume(gen, timeout, model_tag=None, telemetry_job=None):
            return list(chunks)

        llm_mod._consume_with_no_chunk_deadline = _fake_consume
        restore = lambda: setattr(llm_mod, "_consume_with_no_chunk_deadline", orig)
    elif lane == "_astream":
        async def _fake_astream(self, messages, stop=None, run_manager=None, **kw):
            for ch in chunks:
                yield ch

        klass, orig = _patch_parent("_astream", _fake_astream)
        restore = lambda: setattr(klass, "_astream", orig)
    else:
        # ChatResult.generations is a FLAT list of ChatGeneration (langchain
        # contract) — a nested [[gen]] fake makes the override's
        # `result.generations[-1].message` raise and the fail-open block
        # silently skip the line.
        result = SimpleNamespace(
            generations=[SimpleNamespace(message=_chunk(usage=USAGE))]
        )

        def _fake_generate(self, messages, stop=None, run_manager=None, **kw):
            return result

        klass, orig = _patch_parent("_generate", _fake_generate)
        restore = lambda: setattr(klass, "_generate", orig)

    try:
        set_tool_context({"job_id": 4242}, agent_name="code_writer")
        with caplog.at_level(logging.INFO, logger="agents.llm"):
            if lane == "_stream":
                out = list(c._stream([AIMessage(content="hi")]))
            elif lane == "_astream":
                import asyncio

                async def _eat():
                    return [ch async for ch in c._astream([AIMessage(content="hi")])]

                out = asyncio.run(_eat())
            else:
                out = c._generate([AIMessage(content="hi")])
        assert out, f"{lane} must still yield its result"
    finally:
        restore()

    lines = [r for r in caplog.records if "[LLM-CACHE]" in r.getMessage()]
    assert len(lines) == 1, f"exactly one [LLM-CACHE] line for {lane}"
    msg = lines[0].getMessage()
    assert "job=4242" in msg
    assert "agent=code_writer" in msg
    assert "cache_read=8000" in msg
    assert "in=10000" in msg
    assert "out=500" in msg
    assert "hit=0.80" in msg


def test_telemetry_off_no_line(caplog):
    c = _client()
    orig = llm_mod._consume_with_no_chunk_deadline

    def _fake(gen, timeout, model_tag=None, telemetry_job=None):
        return [_chunk(usage=USAGE)]

    llm_mod._consume_with_no_chunk_deadline = _fake
    try:
        set_tool_context({"job_id": 1}, agent_name="code_writer")
        with override_settings(LLM_CACHE_TELEMETRY=False):
            with caplog.at_level(logging.INFO, logger="agents.llm"):
                list(c._stream([AIMessage(content="hi")]))
    finally:
        llm_mod._consume_with_no_chunk_deadline = orig
    assert not [r for r in caplog.records if "[LLM-CACHE]" in r.getMessage()]


def test_raising_scope_cannot_break_the_stream(caplog):
    c = _client()
    orig = llm_mod._consume_with_no_chunk_deadline
    orig_get_state = llm_mod._telemetry_scope

    def _fake(gen, timeout, model_tag=None, telemetry_job=None):
        return [_chunk(usage=USAGE)]

    def _boom():
        raise RuntimeError("context exploded")

    llm_mod._consume_with_no_chunk_deadline = _fake
    llm_mod._telemetry_scope = _boom
    try:
        with caplog.at_level(logging.INFO, logger="agents.llm"):
            out = list(c._stream([AIMessage(content="hi")]))
        assert out, "the stream must survive telemetry internals blowing up"
    finally:
        llm_mod._consume_with_no_chunk_deadline = orig
        llm_mod._telemetry_scope = orig_get_state
    assert not [r for r in caplog.records if "[LLM-CACHE]" in r.getMessage()]


# ---------------------------------------------------------------------------
# Altitude 2: the [MODEL] row token
# ---------------------------------------------------------------------------


def _job(db):
    return ScrapeJob.objects.create(
        url="https://wave69t.example.com/", status="processing",
        input_mode="url_list", page_type="product",
    )


def _model_rows(job_id):
    return list(
        SessionLog.objects.filter(job_id=job_id, content__startswith="[MODEL]")
        .order_by("seq")
    )


def _parse_row(content):
    assert content.startswith("[MODEL] ")
    out = {}
    for tok in content[len("[MODEL] "):].split():
        k, _, v = tok.partition("=")
        out[k] = v
    return out


IDENT = {
    "requested": "litellm/openrouter/deepseek/deepseek-v4.1-flash-1017",
    "effective": "litellm/openrouter/deepseek/deepseek-v4.1-flash-1017",
    "source": "admin",
    "ladder": "default",
}


def _ai_with_cache(content, in_tok, cache_read, out_tok):
    m = AIMessage(content=content)
    m.usage_metadata = {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "input_token_details": {"cache_read": cache_read},
    }
    return m


@pytest.mark.django_db
def test_model_row_sums_tokens_cache_read(db):
    job = _job(db)
    msgs = [
        _ai_with_cache("turn 1", 10_000, 8_000, 400),
        _ai_with_cache("turn 2", 12_000, 11_000, 300),
    ]
    g._persist_agent_logs(
        {"job_id": job.id},
        {"messages": msgs, "_model_identity": dict(IDENT)},
        "code_writer", {},
    )
    rows = _model_rows(job.id)
    assert len(rows) == 1
    p = _parse_row(rows[0].content)
    assert p["tokens_in"] == "22000"
    assert p["tokens_cache_read"] == "19000"
    assert p["tokens_out"] == "700"


@pytest.mark.django_db
def test_model_row_cache_read_without_details_is_zero(db):
    job = _job(db)
    msgs = [_ai_with_cache("turn 1", 5_000, 0, 100)]
    g._persist_agent_logs(
        {"job_id": job.id},
        {"messages": msgs, "_model_identity": dict(IDENT)},
        "code_writer", {},
    )
    p = _parse_row(_model_rows(job.id)[0].content)
    assert p["tokens_cache_read"] == "0"


@pytest.mark.django_db
def test_model_row_dead_reads_na(db):
    job = _job(db)
    g._persist_agent_logs(
        {"job_id": job.id},
        {"messages": [], "_error": "provider 5xx", "_error_class": "TransientError",
         "_model_identity": dict(IDENT)},
        "site_analyzer", {},
    )
    p = _parse_row(_model_rows(job.id)[0].content)
    assert p["tokens_cache_read"] == "na"


# ---------------------------------------------------------------------------
# Parser + report backward compatibility
# ---------------------------------------------------------------------------


def test_parser_defaults_cache_read_na_on_legacy_rows():
    from scraper.admin import _parse_model_row

    legacy = (
        "[MODEL] requested=glm-5-turbo source=env effective=glm-5-turbo ok=1 "
        "swapped=0 agent=cleanup ladder=default llm_calls=3 tokens_in=100 "
        "tokens_out=20 tokens_reasoning=0 err=na"
    )
    p = _parse_model_row(legacy)
    assert p is not None
    assert p["tokens_cache_read"] == "na"


@pytest.mark.django_db
def test_model_report_renders_cache_column(db, admin_client):
    from django.urls import reverse

    job = _job(db)
    msgs = [_ai_with_cache("t", 10_000, 8_000, 400)]
    g._persist_agent_logs(
        {"job_id": job.id},
        {"messages": msgs, "_model_identity": dict(IDENT)},
        "code_writer", {},
    )
    url = reverse("admin:admin_scrapejob_model_report")
    resp = admin_client.get(url)
    assert resp.status_code == 200
    body = resp.content.decode()
    # The template's column header literals (context value renders as the
    # number itself, not the variable name).
    assert "cache_read" in body
    assert "cache hit" in body
    assert "8000" in body
