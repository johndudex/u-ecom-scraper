"""[wave-68 D6.2] Universal [MODEL] row — the A/B measurement.

One SessionLog row per agent invoke, on EVERY path (success AND dead),
replacing the old emission that (a) only fired on the messages path, (b)
read ``result.model_used`` — a dict attribute that can never exist (the
fiction written nowhere), and (c) captured zero tokens. Identity comes
from the build-time stamp injected by _invoke_agent_with_timeout; tokens
and llm_calls are summed PER-INVOKE from the result messages (immune to
same-client re-invoke double-counting; na on dead rows — there are no
messages to sum).

Row contract (whitespace-free values, keys parseable unordered):
[MODEL] requested=<id> source=<admin|env|legacy> effective=<id|na>
  ok=<0|1> swapped=<0|1> agent=<stem> ladder=<default|stretched>
  llm_calls=<n|na> tokens_in=<n|na> tokens_out=<n|na>
  tokens_reasoning=<n|na>
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "webapp")):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

import pytest  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402

import agents.graph as g  # noqa: E402
from scraper.models import ScrapeJob, SessionLog, ToolCallLog  # noqa: E402

IDENT = {
    "requested": "litellm/openrouter/z-ai/glm-5.3-flash",
    "effective": "litellm/openrouter/z-ai/glm-5.3-flash",
    "source": "admin",
    "ladder": "default",
}


def _job(db):
    return ScrapeJob.objects.create(
        url="https://wave68t.example.com/", status="processing",
        input_mode="url_list", page_type="product",
    )


def _rows(job_id):
    return list(
        SessionLog.objects.filter(job_id=job_id, content__startswith="[MODEL]")
        .order_by("seq")
    )


def _parse(row):
    assert row.content.startswith("[MODEL] ")
    out = {}
    for tok in row.content[len("[MODEL] "):].split():
        assert "=" in tok, f"unparseable token in row: {tok!r}"
        k, _, v = tok.partition("=")
        out[k] = v
    return out


def _ai(content="", tokens=None):
    msg = AIMessage(content=content)
    if tokens:
        msg.usage_metadata = tokens
    return msg


@pytest.mark.django_db
class TestUniversalModelRow:
    def test_success_row_with_tokens(self, db):
        job = _job(db)
        msgs = [
            _ai("call 1", {"input_tokens": 1200, "output_tokens": 340,
                           "total_tokens": 1540,
                           "output_token_details": {"reasoning": 210}}),
            _ai("call 2", {"input_tokens": 900, "output_tokens": 60,
                           "total_tokens": 960}),
        ]
        g._persist_agent_logs(
            {"job_id": job.id},
            {"messages": msgs, "_model_identity": dict(IDENT)},
            "cleanup", {},
        )
        rows = _rows(job.id)
        assert len(rows) == 1
        p = _parse(rows[0])
        assert p["requested"] == IDENT["requested"]
        assert p["source"] == "admin"
        assert p["effective"] == IDENT["requested"]
        assert p["ok"] == "1"
        assert p["swapped"] == "0"
        assert p["agent"] == "cleanup"
        assert p["ladder"] == "default"
        assert p["llm_calls"] == "2"
        assert p["tokens_in"] == "2100"
        assert p["tokens_out"] == "400"
        assert p["tokens_reasoning"] == "210"

    def test_dead_invocation_row_ok0_tokens_na(self, db):
        job = _job(db)
        g._persist_agent_logs(
            {"job_id": job.id},
            {"messages": [], "_error": "provider 5xx",
             "_error_class": "TransientError",
             "_model_identity": dict(IDENT)},
            "site_analyzer", {},
        )
        rows = _rows(job.id)
        assert len(rows) == 1, "the dead path must still emit its [MODEL] row"
        p = _parse(rows[0])
        assert p["ok"] == "0"
        assert p["llm_calls"] == "na"
        assert p["tokens_in"] == "na"
        assert p["tokens_out"] == "na"

    def test_swapped_flag(self, db):
        job = _job(db)
        ident = dict(IDENT, effective="glm-5.3-flash")
        g._persist_agent_logs(
            {"job_id": job.id},
            {"messages": [_ai("x")], "_model_identity": ident},
            "cleanup", {},
        )
        p = _parse(_rows(job.id)[0])
        assert p["requested"] == IDENT["requested"]
        assert p["effective"] == "glm-5.3-flash"
        assert p["swapped"] == "1"

    def test_no_identity_no_row(self, db):
        # exotic paths (stub clients) keep the old skip semantics
        job = _job(db)
        g._persist_agent_logs(
            {"job_id": job.id}, {"messages": [_ai("x")]}, "cleanup", {},
        )
        assert _rows(job.id) == []

    def test_wall_clock_death_single_model_row(self, db):
        # [m7] a wall-clock death writes wall_clock_timeout AND
        # dead_invocation ToolCallLog rows (pre-existing doubling) — the
        # [MODEL] row must NOT inherit it: exactly ONE SessionLog row.
        job = _job(db)
        g._persist_agent_logs(
            {"job_id": job.id},
            {"messages": [],
             "_error": "wall-clock timeout after 900s base (thread stopped at 900s)",
             "_error_class": "WallClockTimeout", "_waited_s": 900.0,
             "_model_identity": dict(IDENT)},
            "product_analyzer", {},
        )
        assert len(_rows(job.id)) == 1
        tcls = set(
            ToolCallLog.objects.filter(job_id=job.id).values_list(
                "tool_name", flat=True
            )
        )
        assert tcls == {"wall_clock_timeout", "dead_invocation"}  # unchanged

    def test_writer_row_carries_stretched_ladder(self, db):
        job = _job(db)
        ident = dict(IDENT, requested="glm-5.3-flash", effective="glm-5.3-flash",
                     ladder="stretched")
        g._persist_agent_logs(
            {"job_id": job.id},
            {"messages": [_ai("x")], "_model_identity": ident},
            "code_writer", {},
        )
        assert _parse(_rows(job.id)[0])["ladder"] == "stretched"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
