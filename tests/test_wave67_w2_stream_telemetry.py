"""[wave-67 W2] Writer-window stream telemetry — TTFB + progress, NO actuation.

Plan line: "T1 instruments per-call TTFB + stream progress in writer windows.
The no-progress re-dispatch is NOT shipped in wave-67 — threshold unpinned,
and the proven 8-11min single turns (1372) punish guesswork. Ship the
instrumentation; pin the threshold from one batch day's data; actuate in
wave-68 with zero-TTFB-only trigger."

Scope: the streaming lane in ``agents/llm.py`` — ``_stream`` routes every
``litellm/`` writer call (streaming=True), and its chunk consumer
(``_consume_with_no_chunk_deadline``) is the only place first-chunk timing
and chunk flow are observable. Instrumentation is writer-window-scoped
(``agent_name == "code_writer"``), failure-isolated, and touches NO window,
timeout, retry, or budget: the no-chunk watchdog semantics are byte-preserved.

The worker thread resolves its scope in the CALLER's thread before spawning
(telemetry must not silently die if the context mechanism ever migrates to
real contextvars, which do not propagate to raw threads).

Run: docker compose exec -T -w /app django sh -c 'DJANGO_SETTINGS_MODULE=config.settings PYTHONPATH=/app:/app/webapp pytest tests/test_wave67_w2_stream_telemetry.py -q'
"""
from __future__ import annotations

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "webapp"))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402

llm = pytest.importorskip("agents.llm")
context = pytest.importorskip("agents.tools.context")


@pytest.fixture()
def writer_ctx():
    context.set_tool_context({"job_id": 7}, agent_name="code_writer")
    yield
    context.clear_tool_context()


@pytest.fixture()
def other_ctx():
    context.set_tool_context({"job_id": 8}, agent_name="site_analyzer")
    yield
    context.clear_tool_context()


def _chunk(text: str):
    from types import SimpleNamespace

    return SimpleNamespace(content=text)


class TestWriterStreamTelemetry:
    def test_writer_call_emits_ttfb_first_chunk_and_summary(self, writer_ctx, caplog):
        """A writer-window stream logs a first-chunk TTFB line and a final
        summary (dur/chunks/chars) tagged with the job id."""
        with caplog.at_level("INFO", logger="agents.llm"):
            out = llm._consume_with_no_chunk_deadline(
                iter([_chunk("ab"), _chunk("cde")]), timeout=5.0, poll=0.02
            )
        assert [c.content for c in out] == ["ab", "cde"]
        lines = [r.getMessage() for r in caplog.records if "[LLM-STREAM]" in r.getMessage()]
        assert lines, "writer stream must emit telemetry lines"
        assert any("job=7" in ln and "ttfb=" in ln for ln in lines), lines
        assert any(
            "job=7" in ln and "dur=" in ln and "chunks=2" in ln and "chars=5" in ln
            for ln in lines
        ), lines

    def test_non_writer_call_emits_no_telemetry(self, other_ctx, caplog):
        """Scope guard: only writer windows carry stream telemetry — other
        agents' logs stay untouched."""
        with caplog.at_level("INFO", logger="agents.llm"):
            llm._consume_with_no_chunk_deadline(
                iter([_chunk("x")]), timeout=5.0, poll=0.02
            )
        assert not [
            r for r in caplog.records if "[LLM-STREAM]" in r.getMessage()
        ]

    def test_progress_lines_during_long_stream(self, writer_ctx, caplog, monkeypatch):
        """Long single turns (the proven 8-11min class, 1372) emit periodic
        progress lines — the data wave-68's threshold pinning needs."""
        monkeypatch.setattr(llm, "_WRITER_STREAM_PROGRESS_S", 0.05)

        def gen():
            yield _chunk("a")
            time.sleep(0.18)
            yield _chunk("b")

        with caplog.at_level("INFO", logger="agents.llm"):
            llm._consume_with_no_chunk_deadline(gen(), timeout=5.0, poll=0.02)
        progress = [
            r.getMessage()
            for r in caplog.records
            if "[LLM-STREAM-PROGRESS]" in r.getMessage()
        ]
        assert progress, "long stream must emit progress lines"
        assert all("job=7" in ln for ln in progress)

    def test_stream_failure_reraises_and_still_summarizes(
        self, writer_ctx, caplog
    ):
        """Telemetry is failure-isolated: the mid-stream death propagates
        exactly as before AND the finally-summary still lands."""
        def gen():
            yield _chunk("ab")
            raise RuntimeError("peer closed connection")

        with caplog.at_level("INFO", logger="agents.llm"):
            with pytest.raises(RuntimeError):
                llm._consume_with_no_chunk_deadline(gen(), timeout=5.0, poll=0.02)
        lines = [
            r.getMessage() for r in caplog.records if "[LLM-STREAM]" in r.getMessage()
        ]
        assert any("job=7" in ln and "dur=" in ln for ln in lines), lines

    def test_no_chunk_timeout_semantics_preserved(self, writer_ctx):
        """[guard] The watchdog contract is byte-preserved: a stalled stream
        still raises LLMNoChunkTimeout — telemetry adds zero actuation."""
        import threading

        gate = threading.Event()

        def gen():
            yield _chunk("first")
            gate.wait(timeout=5.0)  # stall past the no-chunk budget
            yield _chunk("never")

        t0 = time.monotonic()
        with pytest.raises(llm.LLMNoChunkTimeout):
            llm._consume_with_no_chunk_deadline(gen(), timeout=0.3, poll=0.02)
        assert time.monotonic() - t0 < 2.0, "abandonment must stay prompt"
        gate.set()

    def test_scope_resolved_in_caller_thread_before_worker_spawn(self):
        """[pin] The scope read happens in the caller's frame BEFORE the
        worker thread starts — raw threads don't inherit contextvars, so a
        worker-side read would silently degrade to no-telemetry."""
        src = open(
            os.path.join(ROOT, "webapp", "agents", "llm.py"), encoding="utf-8"
        ).read()
        i_fn = src.index("def _consume_with_no_chunk_deadline")
        i_thread = src.index("threading.Thread(", i_fn)
        body = src[i_fn:i_thread]
        assert "_writer_stream_job()" in body, (
            "scope must resolve in the caller thread, before the spawn"
        )

    def test_stream_lane_passes_breaker_key_as_model_tag(self):
        """[pin] ``_stream`` tags its telemetry with the breaker key (the
        configured model string) so per-model TTFB is attributable."""
        src = open(
            os.path.join(ROOT, "webapp", "agents", "llm.py"), encoding="utf-8"
        ).read()
        i_stream = src.index("def _stream(")
        i_end = src.index("def _astream(", i_stream)
        assert "model_tag=self._breaker_key()" in src[i_stream:i_end]
        assert "telemetry_job=_writer_stream_job()" in src[i_stream:i_end]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
